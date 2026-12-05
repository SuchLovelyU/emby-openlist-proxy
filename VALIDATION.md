# 本地验证记录

日期：2026-12-05。功能实现和验证均在本地项目及隔离 Docker 容器中完成。经用户授权，本版作为 2026.12.05-4 发布至 GitHub 和 Docker Hub；没有连接、修改或部署现有远程服务器。

## 自动化结果

| 验证 | 结果 |
|---|---|
| 默认容器测试（mock API + 真实 HTTP/Range/HLS 合成回归） | 105 passed，19 skipped |
| 隔离 Emby 4.10.3.0 | 19 passed |
| 隔离 Emby 4.9.1.80 | 19 passed |
| git diff --check | 通过 |
| 非 root 只读容器运行及 /healthz | 通过，uid=10001，healthy=true |

默认运行跳过的 19 项是真实 Emby 模块，已分别在上面两个独立的新 Emby 容器中执行，累计 38 次真实接口测试通过。OpenList/CDN 使用 mock 或本地合成 HTTP 服务，不调用用户的网盘。

新鉴权规则实测覆盖：普通用户、管理员、无媒体库访问权限账号、关闭播放权限账号、可遥控账号均可解析；多个管理员不再导致身份歧义；Token 注销后下一请求拒绝；缺失/无效 Token 拒绝；服务器 API Key 的原始、大写及带连字符形式均被拒绝。

HLS 回归覆盖：相对 URI 改绝对 URI，CJK/emoji/百分号编码，KEY/MAP，GET/HEAD，初始 Range 不截断列表，重定向后的正确基址、循环/次数限制、大小/引用数量限制、超时、非列表响应、缺少 ENDLIST、主列表和不支持的加密拒绝、危险目标与 DNS 重绑定、证书验证与原域名 SNI、凭证不进入日志或 CDN 请求。真实 HTTP 用例模拟客户端仍以 original.strm 作为基址，验证输出的绝对分片地址仍可正确访问，并验证合成媒体分片两次 Range 读取；代理只获取列表，未提前请求视频、密钥或初始化段。

依赖的两个弃用提示（FastAPI telemetry、Starlette TestClient/httpx）已记录在测试输出；本轮未变更固定依赖版本。

## 本地运行镜像与资源

标签：emby-openlist-proxy:local-hls

本地镜像 ID：

~~~text
sha256:1e0c09195fb5d40f0e7bc6c9c37bbfa3e997ddf5d1faabdfd02f325026ba158d
~~~

这是通过验证的本机构建镜像标识；发布标签 suchlovelyu/emby-openlist-proxy:2026.12.05-4 与 latest 使用同一镜像内容。

- docker image ls 的 Size：203 MB。
- docker image inspect 的 Size 原始字段：49,236,523 字节。此 Docker Desktop/containerd 环境与 image ls 的统计口径不同，保留原始结果，不将其当作上传包大小。
- docker stats --no-stream：38.96 MiB / 128 MiB（空闲、无外部请求）。
- /proc/1/status VmRSS：53,156 kB；VmHWM：53,856 kB。RSS 和 Docker cgroup 内存口径不同。
- 运行限制：USER 10001:10001、read-only、/tmp 8 MiB tmpfs、cap_drop=ALL、no-new-privileges、pids_limit=64。
- /healthz：HTTP 200，{"status":"ok"}，不访问 Emby/OpenList/CDN。

上述内存是空闲健康检查时的实测快照，不是 HLS 高并发峰值。生产内存随 HLS_MAX_BYTES、HLS_MAX_REFERENCES 和 MAX_CONCURRENCY 增长。

## 待用户环境验收

新代码尚未部署，所以“真实 Hills + 用户 QuarkTV streaming 资源的开播、拖动、字幕与音轨选择、持续播放流量”仍待验收。当前验证证明接口、认证新规则、播放列表变换及模拟错误基址的回归正确，不宣称已完成真实播放器端到端验收。

建议审查后为目标环境填入 EMBY_SERVICE_TOKEN，并设置 HLS_COMPAT_MODE=true、OPENLIST_DIRECT_VERIFIED=true；保留 OpenList streaming。部署动作需要另行授权。
