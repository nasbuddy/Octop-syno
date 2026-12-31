# Calendar 接口参考

常规日历查询、新增与修改优先使用 `nas_operate` 提供的 `calendar.*` 配方（`calendar.list`、`calendar.todo_lists`、`calendar.events`、`calendar.get`、`calendar.settings`、`calendar.timezones`、`calendar.create`、`calendar.update`）。

以下列出对应的底层 `SYNO.Cal.*` 结构以及尚未封装为配方的日历待办查询结构，供核对版本或在需要调用 `nas_request` 时参考。Calendar 接口将包括字符串在内的参数按 JSON 序列化，因此 `request.encoding` 使用 `json`，`params` 保持自然 JSON。

| 目标 | 配方 / API | method / version | params |
| --- | --- | --- | --- |
| 日历列表 | `calendar.list` (`SYNO.Cal.Cal`) | `list` / 2 | `{"is_todo": false, "is_evt": true}` |
| 待办列表目录 | `calendar.todo_lists` (`SYNO.Cal.Cal`) | `list` / 2 | `{"is_todo": true, "is_evt": false}` |
| 范围内日程 | `calendar.events` (`SYNO.Cal.Event`) | `list` / 1 | `{"cal_id_list": [实际日历ID], "start": 起始Unix秒, "end": 结束Unix秒, "list_repeat": true}` |
| 事件详情 | `calendar.get` (`SYNO.Cal.Event`) | `get` / 1 | `{"evt_id": 实际事件ID}` |
| 新增事件 | `calendar.create` (`SYNO.Cal.Event`) | `create` / 5 | `{"cal_id": 日历ID, "original_cal_id": 日历ID, "summary": 标题, "is_all_day": false, "tz_id": "Asia/Shanghai", "dtstart": 起始Unix秒, "dtend": 结束Unix秒, ...}` |
| 修改事件 | `calendar.update` (`SYNO.Cal.Event`) | `set` / 5 | `{"evt_id": 事件ID, "dav_etag": 并发标记, ...合并后的完整事件字段}` |
| Calendar 用户设置 | `calendar.settings` (`SYNO.Cal.Setting`) | `get` / 2 | `{}` |
| 可用时区 | `calendar.timezones` (`SYNO.Cal.Timezone`) | `list` / 1 | `{}` |
| 未完成待办（需 `nas_request`） | `SYNO.Cal.Todo` | `list` / 1 | `{"cal_id_list": [实际待办日历ID], "list_repeat": false, "filter_due": 3, "filter_complete": 2}` |
| 待办详情（需 `nas_request`） | `SYNO.Cal.Todo` | `get` / 1 | `{"evt_id": 实际待办ID}` |

调用未封装的 `SYNO.Cal.Todo` 时，先通过 `nas_apis` / `nas_describe` 核对版本；`nas_request` 默认只预览，确认后以 `execute=true` 执行。
