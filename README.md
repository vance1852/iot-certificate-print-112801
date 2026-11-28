# 跨窗口证照出纸核验与实体签领

fixtures/site.json 保存场地、设备和业务约定。fixtures/shift.ndjson 为合成班次记录，所有人、设备及凭据编号用于室内联调。

## 现场记录

办件核准版在 cases 中标明，face 识别值为试验用摘要，册式纸有 front、back 两面。纸号来自纸本身，cassettes 镜像登记实际装载的纸号。printer 的 accepted、done 和 jam 表示控制器状态，exit 与 retrieve 是实际出纸和取纸。sheet_face 是光学识别，discard 表示实物退出交付。
服务厅切换采用柜台请求及实物签领消息。photo 校验只使用试验用摘要，没有真实证照图像或身份资料。交付授权以柜台授权票记录，领取事件包含交付实物纸号。

## 办理引擎与柜台应用

hall.py 是纯标准库领域引擎，按实物纸号把三类通道关联到同一条办理链路：

- `done` 只是控制器完成位；册式纸任一面读不到或指纹不符时，纸张转入 `held` 暂扣，先查明实物去向，绝不凭完成位判合格。
- 卡纸取回进入 `retrieved`，由柜台明确处置为 `discarded`（作废退出交付）或 `retained`（保留检查）。只有已作废的前序纸，补打请求才解除门禁；设备抢先补打会被打上 `replacement_unauthorized`，原件作废后才恢复交付资格。
- 同一受理件两张实物同时出现在交付侧时进入冲突，任何一张都不可签领，直到其中一张退出交付范围。
- 改点（relocate）后移交保持 pending：旧厅在制纸张已隔离、或仍由旧厅完成兑付时才收口；掉线厅仍可能出纸，门禁等待实体取纸结果。
- 编号纸按号段（纸号字母前缀）、纸型和纸匣实装镜像分配；已离开纸匣的实物即使没被柜台见过，也禁止再次当空白纸装用。
- 补报读错发生在签领后：保留 `handed` 状态并开立核换；未签领的同类纸只隔离同号段或同器具（同一打印器具）所及范围，不牵连其他纸型。
- 签领核验授权票、在岗柜台、所在厅与交付给本人的实物序列四者一致才放行。

counter_app.py 通过 HTTP 接通 device_feed，把引擎决策回发到设备 outbox。

## 本地回放

使用 Python 3.11 或更新版本，程序仅依赖标准库。在仓库根目录运行 `python3 -m unittest -v` 可检查数据、回放连接与全部办理规则。运行 `python3 device_feed.py inspect` 查看设备消息数。`python3 device_feed.py serve` 在本机 9060 端口开启 HTTP 服务。可通过 --port、--trace 和 --outbox 调整监听端口、输入记录和发件文件。

柜台应用命令（可用 --site、--trace 指定场地与班次）：

- `python3 counter_app.py replay`：回放整条班次，输出办件、实物、窗口、违规与决策总览
- `python3 counter_app.py replay-stop <cursor>`：回放至指定游标后输出快照，用于查看中途卡点
- `python3 counter_app.py windows`：查询每个窗口此刻可办理的签领、签发/补打与核换
- `python3 counter_app.py stuck`：查询卡在哪一次实体取纸（未取回的卡纸、面读暂扣的实物）
- `python3 counter_app.py case <受理件>`：查询受理件状态与各服务厅尚能兑付的领证承诺
- `python3 counter_app.py watch --url http://127.0.0.1:9060`：轮询 HTTP 通道持续接入，并把决策回发 /outbox

设备信封每行包含 cursor、device、event 和 payload。cursor 从 1 开始，表示消息到达顺序；设备自身的时刻、序列和身份保留在 payload。可能晚到的现场消息按样本中的到达顺序回放。

GET /events 的 after 参数是最后读到的 cursor，缺省为 0，limit 在 1 到 250 之间。返回 events 以及可供下次读取的 after。POST /outbox 接收包含 device 和 payload 的 JSON 对象，返回 HTTP 202 表示发件已记入本地文件。实际设备的接收、读回和动作由各设备输入提供。
