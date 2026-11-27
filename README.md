# 跨窗口证照出纸核验与实体签领

fixtures/site.json 保存场地、设备和业务约定。fixtures/shift.ndjson 为合成班次记录，所有人、设备及凭据编号用于室内联调。

## 现场记录

办件核准版在 cases 中标明，face 识别值为试验用摘要，册式纸有 front、back 两面。纸号来自纸本身，cassettes 镜像登记实际装载的纸号。printer 的 accepted、done 和 jam 表示控制器状态，exit 与 retrieve 是实际出纸和取纸。sheet_face 是光学识别，discard 表示实物退出交付。
服务厅切换采用柜台请求及实物签领消息。photo 校验只使用试验用摘要，没有真实证照图像或身份资料。交付授权以柜台授权票记录，领取事件包含交付实物纸号。

## 本地回放

使用 Python 3.11 或更新版本，程序仅依赖标准库。在仓库根目录运行 `python3 -m unittest -v` 可检查数据与回放连接。运行 `python3 device_feed.py inspect` 查看设备消息数。`python3 device_feed.py serve` 在本机 9060 端口开启 HTTP 服务。可通过 --port、--trace 和 --outbox 调整监听端口、输入记录和发件文件。

设备信封每行包含 cursor、device、event 和 payload。cursor 从 1 开始，表示消息到达顺序；设备自身的时刻、序列和身份保留在 payload。可能晚到的现场消息按样本中的到达顺序回放。

GET /events 的 after 参数是最后读到的 cursor，缺省为 0，limit 在 1 到 250 之间。返回 events 以及可供下次读取的 after。POST /outbox 接收包含 device 和 payload 的 JSON 对象，返回 HTTP 202 表示发件已记入本地文件。实际设备的接收、读回和动作由各设备输入提供。
