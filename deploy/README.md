# QAgent 内网部署

LLM Key 只放环境变量或挂载的 `qagent.local.yaml`，不要写进镜像。

## Docker

```bash
cd deploy
export OPENAI_API_KEY=sk-...
export QAGENT_TOKEN=请换成内网口令   # 必填：容器绑定 0.0.0.0，未设口令会拒绝启动
docker compose up -d --build
```

浏览器打开 `http://服务器:8765/`。接口会校验 `Authorization: Bearer <QAGENT_TOKEN>`；页面遇到未授权时会提示输入口令。

> 安全检查：绑定非 `127.0.0.1` 且未配置 `QAGENT_TOKEN` 时服务拒绝启动（防无口令裸奔与 API Key 外泄）。确信网络可信时可在 environment 中加 `QAGENT_ALLOW_NO_TOKEN: "1"` 显式跳过。

飞书事件订阅地址：`https://你的域名/api/feishu/event`  
需配置 `FEISHU_APP_ID`、`FEISHU_APP_SECRET`、`FEISHU_VERIFICATION_TOKEN`。

## Nginx

将 [`nginx.conf`](nginx.conf) 放到站点配置，反代到本机 `8765`。

## 环境变量

| 变量 | 作用 |
|------|------|
| `QAGENT_JOBS_DIR` | 任务目录，默认 `/data/qagent/jobs` |
| `QAGENT_TOKEN` | 共享访问口令；绑定非回环地址时必填（见上方安全检查） |
| `QAGENT_ALLOW_NO_TOKEN` | 设为 `1` 时跳过"非回环必须配口令"检查（自担风险） |
| `OPENAI_API_KEY` / `qagent.local.yaml` | LLM |
| `FEISHU_APP_ID` / `FEISHU_APP_SECRET` | 飞书发消息、下文件 |
| `FEISHU_VERIFICATION_TOKEN` | 事件订阅校验（缺失或不匹配均拒绝，常量时间比较） |
