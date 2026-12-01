# Security model

## 要保护什么

主要目标是避免网页端模型、恶意提示或仓库中的提示注入取得下列能力：

- 读取工作区外文件或常见凭据；
- 把 MCP 参数直接变成 shell 命令；
- 修改执行策略后自行获取更高能力；
- 悄悄把本机服务暴露到公网；
- 在文件已被用户或其他工具修改后盲目覆盖。

## 信任边界

ChatGPT 和 MCP 请求都视为不可信输入。本地 `folderbridge-mcp` 进程与用户明确选择的工作区受信任。一个进程最多接受 16 个互不重复、互不包含的规范化根目录；多工作区工具调用必须使用 `server_info` 返回的 `workspace_id`，每次路径解析只在被选中的根目录内进行。`.folderbridge.json` 只有在用户从本机 CLI 批准其精确 SHA-256 后才可用于任务执行；批准记录位于工作区之外。

文件工具使用应用层路径检查和原子替换，不是内核沙箱。路径解析与真正打开文件之间仍存在理论上的 TOCTOU 窗口；如果另一个本地恶意进程能同时重写目录结构，它通常也已经拥有与本进程相当的本机权限。

## 任务执行边界

`run_task` 比任意 shell 更窄，但不等于安全执行仓库代码：

- 任务命令和参数固定在本机批准配置中；
- 禁止内联 shell/interpreter 入口；
- 不继承秘密、loader、代理等任意环境变量；
- 从清洗后的 PATH 解析可执行文件，拒绝工作区内的可执行文件冒充系统命令；
- 固定工作目录、超时、进程树终止与有界输出；
- 但 `pytest`、`npm run test` 等仍会加载仓库代码，代码可访问网络和用户可访问的文件。

因此，不可信仓库只应使用只读/文件模式，或把整个服务放在一次性 VM/容器里。

## 传输边界

默认 `serve` 继续使用 stdio，不自动开启 HTTP 监听。对 ChatGPT 网页端，可继续使用 OpenAI Secure MCP Tunnel，由官方客户端从本机发起出站 HTTPS。本项目不接触 tunnel runtime API key。是否允许数据进入 ChatGPT、工具审批和工作区治理仍由用户的 OpenAI/ChatGPT 设置决定。

显式启用的 `host` 候选模式持有唯一 `ToolRuntime`，为 OpenAI `attach` relay 和通用 Gateway 提供两个独立的 `127.0.0.1` HTTP 入口。两条入口分别使用随机本地 bearer，执行认证、Host／Origin 校验、请求大小／读取期限及准入限制；共享 Jobs、插件注册表、文件事务和修改锁。凭据位于用户配置目录而非被开放工作区；Windows 依赖该目录的用户 ACL，不能把 POSIX `chmod` 当作 Windows ACL 保证。Host 的单实例 lease 只约束新 Host，因此切换前必须先收束并退出旧 `serve` 进程。

可选 OAuth Gateway 是单独安装的资源服务器，验证外部授权服务器签发的 token，包括签名、有效期、issuer、audience、scope 和 owner subject。公网 token 不透传给私有 Host 或插件。Tailscale Funnel 只能指向已启用 OAuth 的 Gateway，不能直接公开 Host 私有入口；Funnel 的 HTTPS 不替代用户鉴权。核心无第三方依赖，Gateway 通过可选 extra 安装。

传输重连不重放修改；Host 等待执行结果超时时明确报告 `outcome: unknown` 和 `retry_safe: false`。适配器重连不会销毁仍在运行的 Host 的 Jobs／事务，但 Host 进程重启后的耐久恢复未实现。入口有独立并发预算，长 Job、文件事务及外部 GPU／应用资源仍共享全局额度，不能据此承诺各客户端无限并行。

候选部署、兼容性边界、测试证据及回滚步骤见[双入口升级说明](dual-ingress.md)。实际 Funnel、授权服务器和真实客户端端到端验收须在配置后单独完成。

