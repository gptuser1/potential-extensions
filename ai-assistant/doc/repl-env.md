# repl 执行环境（脚本编写指南）

脚本由 `repl.run` service 在 repl 的持久命名空间里 `exec` 执行。写脚本要贴合下面的真实环境。

## 解释器与库

- CPython（Chaquopy，Android），Python 3.10。
- 基线可用：`requests`、`pillow`。
- 可按需声明/已装：`numpy`、`scipy`、`pandas`、`matplotlib`、`lxml`、`cryptography`、`pyyaml` 等（以宿主 `pkgmgr.VERIFIED` 为准）。
- **没有**任意 `pip install`，别在脚本里装包。

## 落盘与共享卷

- 脚本与产物都放 vfs 共享卷的脚本目录（默认 `/<卷名>/scripts/`；卷名用 `ctx.vfs.list('/')` 查）。
- 脚本里读写文件一律用这个目录下的**虚拟绝对路径**，不要用相对路径、不要用 `..`、不要用宿主真实路径。
- 例：`open('/<卷名>/scripts/out.txt','w')`、`plt.savefig('/<卷名>/scripts/plot.png')`。
- 该目录 repl 与 ai-assistant 看到的是同一棵树，产物生成后两边都能取。

## matplotlib 用法（画图必看）

- 必须先用 Agg 后端，否则在无界面环境会失败：
  ```python
  import matplotlib
  matplotlib.use('Agg')
  import matplotlib.pyplot as plt
  import numpy as np
  ```
- 画图后 `plt.savefig('/<卷名>/scripts/<名字>.png', dpi=120)`，再 `plt.close()`。
- 中文字体：默认字体不含中文，标题/标签尽量用英文；确需中文自行设置可用字体路径。
- 采样点别太多，几千点足够；图清晰即可。

## 脚本模板（画一元函数）

```python
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import numpy as np

x = np.linspace(-5, 5, 400)
y = x ** 2
plt.plot(x, y)
plt.title('y = x^2')
plt.xlabel('x'); plt.ylabel('y')
plt.grid(True)
plt.savefig('/<卷名>/scripts/plot_y_x2.png', dpi=120)
plt.close()
print('saved /<卷名>/scripts/plot_y_x2.png')
```

## 约束与坑

- **看门狗超时**：`run_file` 同步执行，受内核看门狗限制（默认 5 秒，用户可在内核设置里调大）。重计算/大图会超时——把重活放 `ctx.task` 后台化、前端轮询产物，或先请用户把超时调大再跑。超时后扩展会被标记停止，需用户重新加载。
- **持久命名空间**：repl 的 `ns` 是全局的，脚本会看到/覆盖已有变量。变量名加前缀避免撞车。
- **无沙箱隔离**：脚本能读写共享卷、能发网络请求，别生成删除/覆盖用户数据的危险操作。
- **失败排查**：报错看 stderr。常见：`ModuleNotFoundError`（库没装，换基线库实现）、`FileNotFoundError`（路径没走已挂载卷的虚拟绝对路径；卷名用 ctx.vfs.list('/') 查）、超时（脚本太重）。据报错改脚本重写盘，让用户重跑。
