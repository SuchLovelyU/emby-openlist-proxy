# 官方接口核实记录

核实于 2026-12-05。只用官方文档、官方源码和隔离 Emby 实测作为依据。以下不是完整 API 规范。

| 官方资料 | 本项目采用的事实 |
|---|---|
| [Emby 用户认证](https://dev.emby.media/doc/restapi/User-Authentication.html) | 登录结果 AccessToken 用 X-Emby-Token 发送；POST /Sessions/Logout 撤销 Token。资料中的 Authorization/DeviceId 是客户端标识，不能直接把 UserId 当作可信身份 |
| [Emby Sessions](https://dev.emby.media/reference/RestAPI/SessionsService/getSessions.html) | GET /Sessions 返回会话及 UserId、DeviceId；遥控权限会改变可见会话集合，必须实测且拒绝歧义 |
| [Emby 用户资料](https://dev.emby.media/reference/RestAPI/UserService/getUsersById.html) | GET /Users/{Id} 返回 UserDto 和 Policy；成功读取不能绑定 Token 身份 |
| [Emby 服务密钥列表](https://dev.emby.media/reference/RestAPI/SessionsService/getAuthKeys.html) | GET /Auth/Keys 官方声明需要管理员认证，支持 StartIndex/Limit。官方响应类型标为 unknown；本项目仅对两个实测版本确认的 Items、TotalRecordCount、AccessToken 模型开放，并拒绝不完整/异常结构。使用请求者自己的 Token，排除服务 API Key，不接受管理能力本身代替播放权限 |
| [Emby 用户查询](https://dev.emby.media/reference/RestAPI/UserService/getUsersQuery.html) | GET /Users/Query 是管理员接口；读取完整用户集合并检查 Policy.IsAdministrator。仅在排除服务 Key 且存在唯一管理员时绑定身份，多管理员拒绝；隐藏/禁用管理员的计数经过真实验证 |
| [Emby Items 查询](https://dev.emby.media/reference/RestAPI/ItemsService/getItems.html) | GET /Items 支持 Ids、UserId、Recursive、Fields、Limit；本项目省略 UserId，通过真实测试确认 Token 自身上下文的资源过滤 |
| [Emby 用户 item](https://dev.emby.media/reference/RestAPI/UserLibraryService/getUsersByUseridItemsById.html) | 返回 item/MediaSources；不能假设按 ID 读取成功就代表可播放；当前核查模型无可靠 PlayAccess 字段 |
| [Emby PlaybackInfo](https://dev.emby.media/reference/RestAPI/MediaInfoService/postItemsByIdPlaybackinfo.html) | POST /Items/{Id}/PlaybackInfo；请求的 MediaSourceId、EnableDirectPlay、EnableDirectStream、EnableTranscoding、IsPlayback、AutoOpenLiveStream；响应 MediaSources、ErrorCode 等。此接口实测不能独立阻止受限资源查询 |
| [Emby 原文件播放 API](https://dev.emby.media/reference/RestAPI/VideoService.html) | 路径支持范围另由隔离 4.9.1.80 的 original 路由行为与用户给定请求约束确定；不扩展到未核实的转码/HLS路径。项目正常处理不调用 original，也不对旧 STRM 链接发探测 |
| [OpenList API 官方索引](https://doc.oplist.org/api/apidocs) / [fs/get 官方接口](https://fox.oplist.org/364155733e0) | POST /api/fs/get，Authorization，path/password；响应业务 code 与 HTTP 状态要分别检查 |
| [OpenList fs/get 源码，固定核查 commit](https://github.com/OpenListTeam/OpenList/blob/ef02ff04f740cbf2811d25698e5442d9ddf8d105/server/handles/fsread.go) | FsGetReq 只有 Path/Password；raw_url 可来自驱动 Link，也可能是本地代理 URL；Header 是 getHeader(meta...) 的 HTML 元数据，未暴露 Link.Header。不能把 header 解释为下载请求头，也不能虚构 refresh 强制刷新能力 |
| [QuarkTV 驱动](https://github.com/OpenListTeam/OpenList/blob/ef02ff04f740cbf2811d25698e5442d9ddf8d105/drivers/quark_uc_tv/driver.go) / [下载 Link](https://github.com/OpenListTeam/OpenList/blob/ef02ff04f740cbf2811d25698e5442d9ddf8d105/drivers/quark_uc_tv/util.go) / [provider 名](https://github.com/OpenListTeam/OpenList/blob/ef02ff04f740cbf2811d25698e5442d9ddf8d105/drivers/quark_uc_tv/meta.go) | provider 为 QuarkTV；原文件下载分支创建的 Link 不附带 HTTP 请求头；另有网盘转码分支，部署应选原文件。本项目不复制其实现，不调用它的私有网盘 API |
| [Nginx location](https://nginx.org/en/docs/http/ngx_http_core_module.html#location) | 最长前缀、^~ 与正则顺序会影响接管；同级 location 不继承彼此配置 |
| [Nginx proxy_pass](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_pass) / [proxy_redirect](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_redirect) | 正则 location 使用无 URI 的 proxy_pass 保留路径和参数；proxy_redirect off 不改写 Location |

真实隔离验证必须与 API 文档并用：文档列出字段，不等于承诺所有部署版本都实现相同的资源授权语义。测试以真实 Emby 4.9.1.80 与 4.10.3.0 为限定依据，两者均执行真实鉴权与撤销回归，未对其他版本做泛化声明。
