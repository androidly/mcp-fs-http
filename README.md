# mcp-fs-http

一个独立的 Streamable HTTP MCP 文件服务，重点是省 token。

特点：

- 只允许访问指定根目录内的路径
- 只允许文本文件，二进制文件直接拒绝
- 支持按行区间读取和替换
- 支持递归搜文件名、目录名、文件内容
- 搜索结果只回片段、路径和行号，不回整文件
- 支持命令执行，只黑名单 `rm`

## 启动

```bash
cd /data/data/com.termux/files/home/mcp-fs-http
python app.py --host 127.0.0.1 --port 8888
```

默认根目录是：

```text
/data/data/com.termux/files/home
```

也可以自己指定：

```bash
python app.py --host 127.0.0.1 --port 8888 --root /data/data/com.termux/files/home
```

## HTTP 端点

- `POST /mcp`：MCP Streamable HTTP 请求
- `GET /mcp`：轻量 SSE 事件流探测
- `DELETE /mcp`：结束会话
- `GET /healthz`：健康检查
- `GET /`：服务信息

## 支持的 MCP 方法

- `initialize`
- `notifications/initialized`
- `ping`
- `tools/list`
- `tools/call`

当前协议版本：

```text
2025-11-25
```

兼容版本：

```text
2025-11-25 / 2025-06-18 / 2025-03-26 / 2024-11-05
```

## 工具列表

- `list_dir`
- `read_lines`
- `replace_lines`
- `append_text`
- `count_text`
- `delete_lines`
- `insert_lines`
- `read_text`
- `run_command`
- `stat_path`
- `search_names`
- `search_content`
- `tree`
- `write_text`

## 示例

初始化：

```bash
curl -s http://127.0.0.1:8888/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"demo","version":"0.0.1"}}}'
```

列工具：

```bash
curl -s http://127.0.0.1:8888/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json' \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}'
```

按行读取：

```bash
curl -s http://127.0.0.1:8888/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json' \
  -d '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"read_lines","arguments":{"path":"app.py","start_line":1,"end_line":20}}}'
```

搜内容：

```bash
curl -s http://127.0.0.1:8888/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json' \
  -d '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"search_content","arguments":{"root":"codex-provider-switch","query":"initialize","glob":"*.py","max_matches":5}}}'
```

SSE 响应：

```bash
curl -s http://127.0.0.1:8888/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: text/event-stream' \
  -d '{"jsonrpc":"2.0","id":5,"method":"ping","params":{}}'
```

执行命令：

```bash
curl -s http://127.0.0.1:8888/mcp \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json' \
  -d '{"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"run_command","arguments":{"command":["rg","-n","SERVER_NAME","mcp-fs-http"],"cwd":".","timeout":10,"max_chars":4000}}}'
```

## 说明

- `replace_lines` 针对已有文件是按闭区间行号替换。
- 新文件或空文件只允许 `start_line=1` 且 `end_line=1`。
- 目录搜索默认会跳过 `.git`、`node_modules`、`dist`、`build`、`__pycache__`、`venv` 这类大目录。
- `run_command` 不做命令白名单，只黑名单 `rm`。
- 命令执行的 `cwd` 会限制在服务根目录内，输出和超时都有硬上限。
