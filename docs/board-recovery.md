# K230D 开发板 · 状态与回退手册

> 最后更新：2026-11-14 17:05
> 适用板卡：CanMV K230D（正点原子 ATK-DNK230D），USB `1209:ABD1`
> 目的：板子当前处于「开发态」，本文保证任何时候都能一条命令回到「出厂态」。

---

## 一、两种状态是什么

| 状态 | `/sdcard` 里的文件名 | 开机行为 | 用途 |
|---|---|---|---|
| **出厂态** | `main.py` | 自动运行 CanMV 官方 LVGL 桌面（Photos / Freeform / Tester / Template…） | 演示、给别人看、恢复原样 |
| **开发态**（当前） | `main_demo.py` | 停在 `>>>` REPL，不跑任何自启脚本 | 用 `mpremote` 推脚本调试 |

**两态之间只差一个文件名。文件内容一字节都没动过。**

原始文件：`/sdcard/main.py`，**202,211 字节 / 3,547 行**
SHA-256：`6f07c109557509a7db788de4ec49bebda9600a5f25784fc6831965bc62b1e9db`
本地备份：`data/board_backup/sdcard_main.py`（同一哈希，2026-11-14 已复校）

---

## 二、回退到出厂（一条命令）

```powershell
cd D:\...\family-guardian
powershell -ExecutionPolicy Bypass -File .\tools\restore_factory.ps1
```

脚本会自动依次做四件事，任一步失败就非零退出、不会静默放过：

1. 通过 MTP 连板子，列出 `sdcard` 当前状态
2. 把 `main_demo.py` 改名回 `main.py`
3. **重新枚举目录确认改名真的生效**（不是"命令返回成功"就算数）
4. 把文件从板上导回本地算 SHA-256，与基线比对 → `MATCHES baseline -- factory bytes intact`

**然后按一下 RESET 键**（或断电重上电），板子就回到开机自启桌面的行为。

> 第 4 步是关键：改名这种操作"返回成功但没生效"是有的，所以必须回读验哈希。

### 其它三个用法

| 命令 | 作用 |
|---|---|
| `... restore_factory.ps1 -DryRun` | 只看当前状态和"将会做什么"，一个字节都不动 |
| `... restore_factory.ps1 -VerifyOnly` | 只读校验：导出 + 比 SHA-256，确认文件没被破坏 |
| `... restore_factory.ps1 -ToDev` | 反向：`main.py` → `main_demo.py`，切回开发态 |

---

## 三、为什么这条路「锁不死」

这是本文最重要的一条：

> **MTP 文件通道与 MicroPython 的 REPL 是两条独立通路。**

所以即使板子被某个死循环彻底占住、Ctrl-C 打不进去、IDE 全灰、`mpremote` 报 `could not enter raw repl`，**文件名照样能改**——`restore_factory.ps1` 用的就是 MTP。

已经验证过的现实案例：2026-11-11 到 11-14 期间，板子被 3,547 行的 LVGL 桌面占死，REPL 连续 145 轮无应答，而同期 MTP 一切正常（能列树、能拷出 202 KB 文件、能改名）。

**唯一的硬性前提：侧边那根 Type-C 必须插着**（它供电 + 出 MTP + 出 COM3）。背部 CH342 那根与回退无关。

---

## 四、当前板子状态（2026-11-14 17:05 实测）

```
device : CanMV
state  :
  FACTORY  main.py        absent
  DEV      main_demo.py   present  -> boots into REPL
  hash   : size=202211  sha256=6f07c109...b1e9db
  verdict: MATCHES baseline -- factory bytes intact
```

回退往返测试已在 17:04 做过一轮完整闭环：

```
main_demo.py --rename--> main.py        hash 一致 ✅
main.py      --rename--> main_demo.py   hash 一致 ✅
```

即：**回退这条路不是"理论上可行"，是当场跑通过的。**

---

## 五、出厂态的其它文件（一个都没动）

| 路径 | 说明 |
|---|---|
| `/sdcard/CanMV Sample/` | 官方示例资源（LVGL 桌面依赖它） |
| `/sdcard/examples/` | 官方例程（`03-Machine/uart.py`、`pin.py` 等） |
| `/sdcard/libs/` | 官方库 |
| `/sdcard/res/` | 资源文件 |
| `/sdcard/revision.txt` | 固件版本说明（697 B） |
| `/data/` | 空目录 |

全程只对 `main.py` 这一个路径做过 rename，没有写入、没有删除。

---

## 六、万一 MTP 也坏了（最坏情况）

按代价从低到高：

1. **重新插拔侧边 Type-C** → Windows 重建设备节点，MTP 通常恢复
2. **换一根数据线 / 换一个 USB 口**（要能传数据，不是纯充电线）
3. **用本地备份重写**：`data\board_backup\sdcard_main.py`（202,211 B，哈希已核）
   —— 需借助 K230BurningTool 或 MTP 写入工具，属"内容级恢复"，比改名重
4. **重刷官方固件**：K230 Burning Tool + 嘉楠官方镜像，回到完全出厂

前两级基本能覆盖所有现实情况；第 3、4 级是兜底，正常不会用到。

---

## 七、相关工具清单

| 工具 | 作用 |
|---|---|
| `tools/restore_factory.ps1` | **本文主角**：出厂态/开发态双向切换 + 哈希校验 |
| `tools/wpd_probe.ps1` | 只读列出板内文件树（`-Depth` / `-Sub`） |
| `tools/wpd_get.ps1` | 只读把板内文件拷到本地 |
| `tools/wpd_rename.ps1` | 单文件改名（`restore_factory.ps1` 的底层动作） |
| `tools/board_grab.py` | 蹲 COM3 抢 raw REPL，把端侧脚本推进 RAM（不写 flash） |

> 脚本全部保持纯 ASCII：PowerShell 5.1 按 GBK 读脚本，混中文会乱码报错。
