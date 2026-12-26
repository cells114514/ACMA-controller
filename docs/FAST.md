# Fast · 单步流式控制实验分支

本分支从 0.3.0 的 2484739 派生。原有 SDK、HTTP 和控制队列继续可用。新增接口只从 Python SDK 显式启动，默认仅观察和定位。控制器没有模型时仍可用原接口。

## 运行结构

1. 外部调用者提交一个原子目标，明确提供 PID、窗口句柄、唯一可访问名称和定位指令。一次只接收一个目标，未实现多步预测。
2. 独立线程持续接收最新 RGB 桌面，推理期间继续更新画面。会话最多缓存 16 个目标。重复定位要求目标、窗口、指令、分辨率和局部 44×24 像素一致。可选 DINOv2-S 在每个任务取样时比较全局特征。未命中时请求本机 Reflex 服务。
3. 模型只输出屏幕坐标。控制器经原账本读取窗口元素，要求完整、唯一、位置相符。启用执行后只派发前台单击，使用已有元素令牌和命中检查。Worker 在派发前复核会话、来源观察、时限、目标区域和控制状态。画面和验证存在时间差，不能保证快速移动目标必然命中。
4. 原 Worker 是唯一输入写入者。观察、动作、回读共享 task_id。实际点击返回 action，独立回读返回 readback。调用者须检查两者及目标具体状态。确认输入不代表任务完成。未决、超时、失去回读时不得自动重发。用 controller.status(action_id) 复查原动作。
5. 暂停、停止、恢复、VM 变更或断流使旧会话失效。退出上下文后重建会话，提供新的连接身份和首帧。

## 安装和使用

先按 [部署说明](SETUP.md) 配置已有控制器。请在专用、获准采集的单屏测试桌面上运行。截图可能包含桌面所有可见内容。模型只访问 127.0.0.1，请确认端口上的服务由你控制。

安装控制器时使用 python -m pip install ".[fast]"。Hyper-V 通道需要宿主与访客机均使用 Windows Python 3.12 以上，并从 [hv-duplex](https://github.com/cells114514/hv-duplex) 源码安装 hv-duplex 0.1.0（测试版本 5c3059e）。可选 DinoGuard 需要本地 DINOv2-S 权重、PyTorch、NumPy 和支持 Dinov2Model 的 Transformers。使用纯 PyTorch 环境或在启动前设置 USE_TF=0。模型权重、服务程序和 VM 凭据不随包发布。

下例接收已启动并 resume 的 controller。先启动兼容 OpenAI chat completions 的本地 Reflex 服务，模型别名为 reflex。模型输出格式为 CLICK(x,y)，两轴范围 0 到 999。可通过 prompt 参数传入模型配套系统提示词。示例不会派发输入。

```python
from acma_controller.fast_model import Reflex, DinoGuard

def preview(controller, source, port, pid, hwnd, model_path, prompt):
    model = Reflex(port, prompt=prompt)
    vision = DinoGuard(model_path)
    with controller.fast(source, model, vision=vision) as stream:
        job = stream.submit(pid=pid, window_id=hwnd, label="查看",
                            goal="Click the View ribbon tab (查看).", seconds=15)
        return job.result(timeout=20)
```

仅在受控测试中将 execute=True 传给 controller.fast。外层 Future 等待超时不会撤销已派发动作。自定义模型实现应设置有限推理超时。紧急暂停仍走 controller.control("pause")。Fast 只约束本会话的动作，主线既有路径的行为不变。

## 画面通道

可以注入受信任的自定义 source。其 vm_id 必须匹配绑定 VM，read() 阻塞至新帧并返回 acma_controller.fast.Frame，close() 须唤醒读取。序号从 1 连续递增，captured 使用宿主 time.monotonic() 秒，必须代表采集开始的保守下界。图像使用单显示器原始物理像素。普通心跳不得冒充新采集。

内置 HyperVSource 使用 hv_duplex.wire 和单独的 FAST 只读协议。需要已注册的专用 Hyper-V Socket 服务 UUID。每次由宿主生成新的 uuid.uuid4() 和 secrets.token_bytes(32)，通过受信任的私有通道交付给指定访客机，禁止写入日志和命令行。宿主在模型准备好后调用以下入口。访客机在监听建立后 16 秒内连接。握手后立即启动会话。

```python
# 宿主
from acma_controller.fast_hv import HyperVSource
source = HyperVSource.accept(controller.config.vm_id, service, generation, key, fps=12)
with controller.fast(source, model, vision=vision) as stream:
    result = stream.submit(pid=pid, window_id=hwnd, label="查看",
                           goal="Click the View ribbon tab (查看).").result(timeout=20)
```

```python
# 访客机交互会话中的独立 Python 进程
from acma_controller.fast_hv import guest
guest(service, generation, key)
```

使用 Hyper-V 对端分区检查和双向认证。图像通道按请求重新采集，通过 Pillow ImageGrab 获取桌面，首帧、窗口变化和每第 45 帧传全图，其他帧传变化矩形或重新采集后相同的确认。图像单包上限 4 MiB。序号中断、无基线增量、错误窗口和超龄帧均无法授权点击。服务注册、密钥交付、进程部署和注销由部署方管理。此通道不兼容原实验 op 9，不接受输入命令。

## 验证范围

在仓库根目录执行 python -m unittest discover -s tests。缺少 hv-duplex 时通道测试会跳过。专项覆盖本地套接字、模拟访客机、真实 SDK / SQLite / Worker、画面变化与断序、过期帧、错窗、重复标签、末次查窗暂停和缺失回读。

以上 HyperVSource 为兼容通道。fast.2 新增 [NativeSource 原生通道](NATIVE.md)，支持 DXGI、UIA 事件订阅和异步输入 ACK，已在 Hyper-V 访客机上测试。两种协议使用各自的访客机程序。
