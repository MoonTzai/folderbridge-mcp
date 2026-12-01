# Experimental shared Host and OAuth Gateway

> **Experimental in 0.9.0.** The default Windows launcher and OpenAI Secure MCP Tunnel still use the established stdio path. The shared Host, relay and Gateway are opt-in development features, not an automatic public deployment. Local integration tests exist; real Tailscale Funnel, external OAuth login/refresh and Gemini dual-client acceptance remain outstanding.

## Architecture

```mermaid
flowchart TD
  A[ChatGPT] --> T[OpenAI Secure MCP Tunnel]
  T --> R[attach stdio relay]
  B[Generic remote MCP client] --> F[Tailscale Funnel]
  F --> G[OAuth Gateway]
  R --> P[Private OpenAI loopback ingress]
  G --> Q[Private Gateway loopback ingress]
  P --> H[One shared ToolRuntime]
  Q --> H
  H --> S[Workspace permissions, plugins, skills, jobs, transactions and mutation locks]
```

Both private ingress listeners bind to 127.0.0.1 and use independent generated local bearer tokens. The Gateway is a separately installed OAuth resource server. Never expose the private Host listeners directly to the internet. Funnel provides HTTPS routing, not user authorization.

Each ingress reserves control and data capacity; shared long jobs, GPU and application resources are still bounded globally. The common runtime preserves existing exact-hash plugin approvals and workspace mutation protection. Connection replacement does not destroy jobs while the Host survives. Host restart does not provide persistent job or transaction recovery. If an outcome is unknown, check actual state before considering another mutation; do not replay blindly.

## Experimental setup (Windows)

1. Record the existing Tunnel profile, workspace selection, permission/capability settings and rollback executable. Drain existing jobs and transactions and stop legacy `serve` processes before starting the Host. Do not run a second independent runtime against the same workspaces.
2. In a separate terminal, start the new executable with `FolderBridge.exe host --from-launcher`. This reuses the selected workspaces and existing permission settings. The Host creates per-user credentials outside the workspace. Do not share or publish them.
3. Preserve the existing OpenAI Tunnel ID and runtime key. Manually change the existing profile's local upstream command to the new executable with the argument `attach`. For a combined command use an explicit quoted executable path with forward slashes on Windows. Start the official tunnel client with `tunnel-client.exe run --profile YOUR_EXISTING_PROFILE`. The current desktop launcher still generates legacy `serve` profiles; do not use its Apply/Start controls in shared-Host mode.
4. From the source checkout, create an isolated Python environment and install the optional gateway extra using `python -m pip install -e ".[gateway]"`. Copy [the example configuration](../examples/gateway.example.toml) to a private location. Configure the actual public HTTPS resource URL, external authorization-server issuer/JWKS and explicitly allowed owner subject(s). Do not put real credentials in a repository. The required scope is `folderbridge:access`; the issuer, audience, expiration, signature and owner subject must match. Supply the OAuth provider configuration separately.
5. Start `python -m folderbridge_mcp.gateway --config PATH_TO_PRIVATE_GATEWAY_TOML` in that environment. The default local port is 8766. Before exposing it, verify protected-resource discovery and rejection of anonymous, invalid and unauthorized tokens. The Gateway checks Host and Origin; use the configured public host for local verification. A Host restart rotates its local credentials; restart the Gateway as appropriate.
6. Only after authentication is verified, configure Tailscale Funnel to forward to the **Gateway**, not the Host. For supported Tailscale CLI versions, the command is `tailscale funnel --bg --https=443 http://127.0.0.1:8766`; verify the current CLI help. The full site must preserve both `/mcp/v1` and OAuth discovery routes. Use the actual public address as the resource/audience. Verify real OAuth authorization-code/PKCE login and refresh before granting client access.

## Acceptance and rollback

Check both clients' tool catalog, actual read-only operations, complete result text and media, shared jobs and cancellation, and conflict-safe writes in an isolated test workspace before relying on dual-client operation. Gemini's product availability, protocol support and OAuth requirements may change; consult its current documentation.

To roll back, drain jobs/transactions, disable only this Funnel mapping, stop Gateway and Host, restore the original Tunnel profile and executable, and confirm the legacy connection's runtime version and tool behavior. Do not reset unrelated Funnel mappings or delete user plugin approvals.

See [security model](security-model.md), [OpenAI Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels), [Tailscale Funnel](https://tailscale.com/docs/features/tailscale-funnel), [MCP authorization](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization) and [Google Connected Apps MCP OAuth](https://developers.google.com/connected-apps/mcp/oauth).

## 中文摘要

0.9.0 中共享 Host 和 OAuth Gateway 属于显式启用的实验性功能，原有 OpenAI Tunnel/stdio 仍为默认路径。双入口复用同一个工作区权限、插件注册表、Jobs、事务和修改锁；不得同时运行指向相同目录的旧 Runtime。公网只能指向已经启用并验证 OAuth 的 Gateway，不能公开 Host 私有端口。现阶段尚未完成真实 Funnel、外部授权服务与 Gemini 双端验收，GUI 也尚未接管共享 Host 生命周期。切换前应先收束任务、备份原配置；遇到结果未知的写入先查询实际状态，不盲目重试。
