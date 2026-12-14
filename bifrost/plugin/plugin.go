// Package pocauthz puts Bifrost under the PoC's policy decision point (poc/pdp.py), the way
// agentgateway's extAuthz does:
//
//   - /mcp: every request goes to the PDP's /authz/mcp-gateway first. The PDP checks the user's token,
//     decides tool calls and resource access with the same rules as the built-in gateway, and mints the
//     request's Txn-Token. On allow, the plugin swaps the user's token for one to the registry (RFC 8693)
//     and adds the Txn-Token; tools/list answers are cut down to the tools this runtime may see.
//   - /agents/a2a/{agent}/...: every request goes to the PDP's /authz/a2a (approvals, 404 for hidden
//     agents, refusals with reasons). On allow, the user's token is swapped for one to that agent.
//
// Bifrost prefixes an MCP server's tools with its name ("registry-invoke_agent"). Callers see and use the
// plain names, as with the other gateways; the plugin adds and removes the prefix.
package pocauthz

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"strings"
	"sync"
	"time"

	"github.com/maximhq/bifrost/core/schemas"
)

const PluginName = "pocauthz"

type Config struct {
	PDPURL           string `json:"pdp_url"`           // poc/pdp.py
	TokenURL         string `json:"token_url"`         // the IdP's token endpoint
	ClientID         string `json:"client_id"`         // the gateway's client (agent-gateway)
	ClientSecret     string `json:"client_secret"`     //
	MCPClient        string `json:"mcp_client"`        // Bifrost's name for the registry: the tool prefix
	RegistryAudience string `json:"registry_audience"` // agent-registry
}

type Plugin struct {
	cfg    Config
	http   *http.Client
	mu     sync.Mutex
	tokens map[string]cachedToken
}

type cachedToken struct {
	value   string
	expires time.Time
}

type ctxKey string

const allowedToolsKey ctxKey = "pocauthz-allowed-tools"

// Init takes the plugin's "config" object from Bifrost's config.json.
func Init(raw any) (*Plugin, error) {
	var cfg Config
	b, err := json.Marshal(raw)
	if err != nil {
		return nil, err
	}
	if err := json.Unmarshal(b, &cfg); err != nil {
		return nil, fmt.Errorf("pocauthz config: %w", err)
	}
	if cfg.PDPURL == "" || cfg.TokenURL == "" || cfg.ClientID == "" || cfg.MCPClient == "" || cfg.RegistryAudience == "" {
		return nil, fmt.Errorf("pocauthz config needs pdp_url, token_url, client_id, mcp_client and registry_audience")
	}
	return &Plugin{cfg: cfg, http: &http.Client{Timeout: 30 * time.Second}, tokens: map[string]cachedToken{}}, nil
}

func (p *Plugin) GetName() string { return PluginName }
func (p *Plugin) Cleanup() error  { return nil }

func logf(format string, a ...any) { fmt.Fprintf(os.Stderr, "[pocauthz] "+format+"\n", a...) }

func (p *Plugin) HTTPTransportPreAuthHook(_ *schemas.BifrostContext, _ *schemas.HTTPRequest) (*schemas.HTTPResponse, error) {
	return nil, nil
}

func (p *Plugin) HTTPTransportPreHook(ctx *schemas.BifrostContext, req *schemas.HTTPRequest) (*schemas.HTTPResponse, error) {
	switch {
	case req.Path == "/mcp":
		return p.mcp(ctx, req)
	case strings.HasPrefix(req.Path, "/agents/a2a/"):
		return p.a2a(req)
	}
	return nil, nil
}

// --- MCP ------------------------------------------------------------------------------------------

func (p *Plugin) prefix() string { return p.cfg.MCPClient + "-" }

func (p *Plugin) mcp(ctx *schemas.BifrostContext, req *schemas.HTTPRequest) (*schemas.HTTPResponse, error) {
	var rpc map[string]any
	if len(req.Body) > 0 {
		if err := json.Unmarshal(req.Body, &rpc); err != nil {
			return jsonResponse(400, map[string]any{"jsonrpc": "2.0", "id": nil,
				"error": map[string]any{"code": -32700, "message": "parse error (batches are not supported)"}}), nil
		}
	}
	method, _ := rpc["method"].(string)
	params, _ := rpc["params"].(map[string]any)
	// The PDP judges the name the caller knows; the registry behind Bifrost gets the prefixed one.
	if method == "tools/call" && params != nil {
		if name, _ := params["name"].(string); strings.HasPrefix(name, p.prefix()) {
			params["name"] = strings.TrimPrefix(name, p.prefix())
		}
	}
	plain, _ := json.Marshal(rpc)
	if rpc == nil {
		plain = nil
	}
	subject := bearer(req)
	decision, err := p.askPDP("/authz/mcp-gateway", req.Method, plain, map[string]string{
		"x-subject-token": subject,
		"traceparent":     req.CaseInsensitiveHeaderLookup("traceparent"),
	})
	if err != nil {
		logf("PDP unreachable: %v", err)
		return textResponse(503, "policy decision point unavailable"), nil
	}
	if decision.StatusCode != 200 || decision.Header.Get("X-Authz-Final") != "" {
		return decision.relay(), nil
	}
	var allow struct {
		Tools []string `json:"tools"`
	}
	_ = json.Unmarshal(decision.Body, &allow)
	ctx.SetValue(allowedToolsKey, allow.Tools)
	if method == "" {
		return nil, nil // GET/DELETE on the session: nothing goes to the registry
	}
	registryToken, err := p.exchange(subject, p.cfg.RegistryAudience)
	if err != nil {
		logf("token exchange for the registry failed: %v", err)
		return textResponse(502, "token exchange failed"), nil
	}
	setHeader(req, "Authorization", "Bearer "+registryToken)
	setHeader(req, "Txn-Token", decision.Header.Get("Txn-Token"))
	if method == "tools/call" && params != nil {
		params["name"] = p.prefix() + fmt.Sprint(params["name"])
		req.Body, _ = json.Marshal(rpc)
		// Newer MCP clients (Claude Code among them) repeat the tool name in an Mcp-Name header, and
		// Bifrost refuses a request whose header and body disagree
		if req.CaseInsensitiveHeaderLookup("Mcp-Name") != "" {
			setHeader(req, "Mcp-Name", fmt.Sprint(params["name"]))
		}
	}
	return nil, nil
}

// HTTPTransportPostHook cuts a tools/list answer down to the tools the PDP allowed, without the prefix.
func (p *Plugin) HTTPTransportPostHook(ctx *schemas.BifrostContext, req *schemas.HTTPRequest, resp *schemas.HTTPResponse) error {
	if req.Path != "/mcp" || resp == nil || len(resp.Body) == 0 {
		return nil
	}
	var rpc map[string]any
	if json.Unmarshal(req.Body, &rpc) != nil || rpc["method"] != "tools/list" {
		return nil
	}
	allowed, _ := ctx.Value(allowedToolsKey).([]string)
	keep := map[string]bool{}
	for _, t := range allowed {
		keep[t] = true
	}
	resp.Body = rewriteJSONRPC(resp.Body, func(msg map[string]any) {
		result, _ := msg["result"].(map[string]any)
		tools, _ := result["tools"].([]any)
		if result == nil {
			return
		}
		out := []any{}
		for _, t := range tools {
			tool, _ := t.(map[string]any)
			if tool == nil {
				continue
			}
			name := strings.TrimPrefix(fmt.Sprint(tool["name"]), p.prefix())
			if keep[name] {
				tool["name"] = name
				out = append(out, tool)
			}
		}
		result["tools"] = out
	})
	return nil
}

// rewriteJSONRPC applies fn to a JSON body, or to each data line of a text/event-stream body.
func rewriteJSONRPC(body []byte, fn func(map[string]any)) []byte {
	apply := func(raw []byte) []byte {
		var msg map[string]any
		if json.Unmarshal(raw, &msg) != nil {
			return raw
		}
		fn(msg)
		out, err := json.Marshal(msg)
		if err != nil {
			return raw
		}
		return out
	}
	trimmed := bytes.TrimSpace(body)
	if len(trimmed) > 0 && trimmed[0] == '{' {
		return apply(trimmed)
	}
	lines := bytes.Split(body, []byte("\n"))
	for i, line := range lines {
		if data, ok := bytes.CutPrefix(line, []byte("data:")); ok {
			lines[i] = append([]byte("data: "), apply(bytes.TrimSpace(data))...)
		}
	}
	return bytes.Join(lines, []byte("\n"))
}

// --- A2A ------------------------------------------------------------------------------------------

var notFound = func() *schemas.HTTPResponse { return textResponse(404, "route not found") }

func (p *Plugin) a2a(req *schemas.HTTPRequest) (*schemas.HTTPResponse, error) {
	// /agents/a2a/{agent}/json-rpc[/] or /agents/a2a/{agent}/.well-known/agent-card.json
	rest := strings.TrimPrefix(req.Path, "/agents/a2a/")
	agent, route, _ := strings.Cut(rest, "/")
	var original string
	switch strings.TrimSuffix(route, "/") {
	case "json-rpc":
		original = "/agents/" + agent + "/a2a"
	case ".well-known/agent-card.json":
		original = "/agents/" + agent + "/.well-known/agent-card.json"
	default: // the PoC's agents speak JSON-RPC only; Bifrost's REST binding and push relay stay closed
		return notFound(), nil
	}
	subject := bearer(req)
	decision, err := p.askPDP("/authz/a2a", req.Method, req.Body, map[string]string{
		"x-subject-token": subject,
		"x-original-path": original,
		"txn-token":       req.CaseInsensitiveHeaderLookup("txn-token"),
		"traceparent":     req.CaseInsensitiveHeaderLookup("traceparent"),
	})
	if err != nil {
		logf("PDP unreachable: %v", err)
		return textResponse(503, "policy decision point unavailable"), nil
	}
	if decision.StatusCode != 200 {
		return decision.relay(), nil
	}
	agentToken, err := p.exchange(subject, "agent:"+agent)
	if err != nil {
		logf("token exchange for agent %s failed: %v", agent, err)
		return textResponse(502, "token exchange failed"), nil
	}
	setHeader(req, "Authorization", "Bearer "+agentToken)
	setHeader(req, "Txn-Token", decision.Header.Get("Txn-Token"))
	return nil, nil
}

// --- PDP and IdP calls ----------------------------------------------------------------------------

type pdpAnswer struct {
	StatusCode int
	Header     http.Header
	Body       []byte
}

func (a pdpAnswer) relay() *schemas.HTTPResponse {
	ct := a.Header.Get("Content-Type")
	if ct == "" {
		ct = "application/json"
	}
	return &schemas.HTTPResponse{StatusCode: a.StatusCode, Headers: map[string]string{"Content-Type": ct}, Body: a.Body}
}

func (p *Plugin) askPDP(path, method string, body []byte, headers map[string]string) (pdpAnswer, error) {
	r, err := http.NewRequest(method, p.cfg.PDPURL+path, bytes.NewReader(body))
	if err != nil {
		return pdpAnswer{}, err
	}
	for k, v := range headers {
		if v != "" {
			r.Header.Set(k, v)
		}
	}
	resp, err := p.http.Do(r)
	if err != nil {
		return pdpAnswer{}, err
	}
	defer resp.Body.Close()
	b, err := io.ReadAll(resp.Body)
	return pdpAnswer{resp.StatusCode, resp.Header, b}, err
}

// exchange swaps the caller's token for one bound to audience (RFC 8693), cached until shortly before it expires.
func (p *Plugin) exchange(subject, audience string) (string, error) {
	sum := sha256.Sum256([]byte(subject))
	key := hex.EncodeToString(sum[:]) + "|" + audience
	p.mu.Lock()
	if c, ok := p.tokens[key]; ok && time.Until(c.expires) > 30*time.Second {
		p.mu.Unlock()
		return c.value, nil
	}
	p.mu.Unlock()
	form := url.Values{
		"grant_type":         {"urn:ietf:params:oauth:grant-type:token-exchange"},
		"client_id":          {p.cfg.ClientID},
		"client_secret":      {p.cfg.ClientSecret},
		"subject_token":      {subject},
		"subject_token_type": {"urn:ietf:params:oauth:token-type:access_token"},
		"audience":           {audience},
	}
	resp, err := p.http.PostForm(p.cfg.TokenURL, form)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	var out struct {
		AccessToken string `json:"access_token"`
		ExpiresIn   int    `json:"expires_in"`
		Error       string `json:"error"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return "", err
	}
	if resp.StatusCode != 200 || out.AccessToken == "" {
		return "", fmt.Errorf("HTTP %d %s", resp.StatusCode, out.Error)
	}
	p.mu.Lock()
	p.tokens[key] = cachedToken{out.AccessToken, time.Now().Add(time.Duration(out.ExpiresIn) * time.Second)}
	if len(p.tokens) > 10000 { // a PoC cache: drop everything rather than track expiry per entry
		p.tokens = map[string]cachedToken{key: p.tokens[key]}
	}
	p.mu.Unlock()
	return out.AccessToken, nil
}

// --- helpers --------------------------------------------------------------------------------------

func bearer(req *schemas.HTTPRequest) string {
	v := req.CaseInsensitiveHeaderLookup("Authorization")
	if len(v) > 7 && strings.EqualFold(v[:7], "bearer ") {
		return strings.TrimSpace(v[7:])
	}
	return ""
}

func setHeader(req *schemas.HTTPRequest, key, value string) {
	for k := range req.Headers {
		if strings.EqualFold(k, key) {
			delete(req.Headers, k)
		}
	}
	if value != "" {
		req.Headers[key] = value
	}
}

func jsonResponse(status int, v any) *schemas.HTTPResponse {
	b, _ := json.Marshal(v)
	return &schemas.HTTPResponse{StatusCode: status, Headers: map[string]string{"Content-Type": "application/json"}, Body: b}
}

func textResponse(status int, text string) *schemas.HTTPResponse {
	return &schemas.HTTPResponse{StatusCode: status, Headers: map[string]string{"Content-Type": "text/plain"}, Body: []byte(text)}
}

func (p *Plugin) HTTPTransportResponseHeadersHook(_ *schemas.BifrostContext, _ *schemas.HTTPRequest, _ *schemas.HTTPResponseMetadata) error {
	return nil
}

func (p *Plugin) HTTPTransportStreamChunkHook(_ *schemas.BifrostContext, _ *schemas.HTTPRequest, chunk *schemas.BifrostStreamChunk) (*schemas.BifrostStreamChunk, error) {
	return chunk, nil
}
