# gateway/debounce

5s 单 Key 滑动防抖聚合器。收到消息后追加到 Redis List，刷新 TTL；TTL 到期后 Consumer 从 List 取出全部消息，拼接为批次上下文，推送至 AI 中台理解层。