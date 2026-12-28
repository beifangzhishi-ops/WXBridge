# WXBridge 使用说明

WXBridge 是严格只读的微信本地数据访问工具。仅在 6v 部署一个公开的
`WXBridge.exe`，两台 Windows 机器分别运行同样的 Python HTTP API。
noha 不需要 EXE。旧版 WXBridge CLI 已删除，**上游 CLI 未修改**。

## 四个命令

```powershell
WXBridge.exe                                  # 无参数显示帮助
WXBridge.exe chats                            # 最近 20 个聊天
WXBridge.exe chats --keyword "狂人"           # 查人或群
WXBridge.exe messages --chat "狂人"           # 最近 30 条消息
WXBridge.exe messages --chat "狂人" --keyword "论文"
WXBridge.exe files --chat "狂人"              # 最近 20 个附件元数据
WXBridge.exe files --chat "狂人" --id "message__message_3.db:602"
WXBridge.exe moments                          # 最近 20 条朋友圈
WXBridge.exe moments --interactions           # 朋友圈互动
WXBridge.exe --node noha chats                # 只读 noha 上的数据
WXBridge.exe --account work chats             # 指定账号（可配置别名）
```

不会自动下载文件；`files --id` 返回已下载文件的本机路径，交给 CCM
在返回的 `environment_id` 对应的电脑上读取。`chats`、`messages`、
`files`、`moments` 的 `--limit` 都有默认值，并可用 `--offset` 继续查找。
按昵称查找优先精确匹配；只有模糊搜索结果唯一时才自动解析，重名或多结果会报错。

## 账号和机器

默认并行查询两台电脑，分别返回 `results.6v` 和 `results.noha`。
每台电脑独立应用条数和分页参数，`environment_id` 标明数据来源。
两端成功时 `status` 为 `ok`，退出码为 0。一端失败时为 `partial`，
两端失败时为 `failed`，退出码均为 4。标准输出保留成功结果和各端错误。

在命令前加 `--node 6v` 或 `--node noha` 时只查指定电脑，直接返回该机数据。
`--account` 或 6v 的 `.state/accounts.json` 中配置的默认账号用于过滤各端缓存。
未指定账号且无默认账号时，各端读取自己的缓存账号。微信关闭时也可查本机历史。

配置、部署与安全说明见 [REMOTE_API.md](REMOTE_API.md)、
[EXE_BUILD.md](EXE_BUILD.md) 和根目录 [README.md](../README.md)。
