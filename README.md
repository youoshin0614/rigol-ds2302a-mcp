# Rigol DS2302A MCP Server

> **用自然语言让 AI Agent 自动化控制 Rigol DS2302A（兼容 DS2000A 系列）示波器**：基于 Python + FastMCP，通过纯原生 TCP Socket（**无需安装 NI-VISA**）实现示波器参数配置、自动测量、电源纹波 FFT 分析、RAW 深存储分块导出、截图保存、长时间轮询与阈值 PASS/FAIL 验收，并附带可直接挂载到 **Antigravity（反重力）** 的操作规范 Skill。

## 核心特性

- **零 NI-VISA 依赖**：纯原生 TCP Socket 直连示波器 SCPI 端口（默认 `5555`），内置线程安全 `RLock`、断线自动重连、IEEE 488.2 二进制块解析与尾随 `\r`/`\n` 清理。
- **13 个高可用 MCP Tools**：覆盖基础透传、通道/时基/边沿触发配置、批量测量、电源纹波分析、截图/波形导出、定时轮询与阈值判定。
- **高精度电源纹波分析**：自动切换 `AC` 耦合 + `20MHz` 带宽限制，支持 `NORM` / `RAW` 双模式，内置 **Hann 窗 + 对数域 3 点抛物线插值 FFT** 提取前 3 个主频峰值（开关频率与谐波），并输出过冲/振铃统计。
- **深存储 RAW 分块读取**：自动执行 `:STOP` 并按最多 `250,000` 点/块分块拉取拼接，避免长缓冲超时与截断。
- **配套 Antigravity Skill**：内置 [`skills/rigol-ds2302a/SKILL.md`](skills/rigol-ds2302a/SKILL.md)，约束双通道安全、DS2000A 测量语法、`9.9E37` 无效值排查与结构化测试报告模板。

---

## 一、反重力（Antigravity）一键快速安装 Prompt

直接将下面整段 Prompt 复制粘贴发送给 **Antigravity**，Agent 会自动完成克隆、建虚拟环境、跑单元测试、写入 MCP 配置以及安装 Skill（将示波器 IP 替换为你的实际地址即可）：

```text
请帮我一键安装并配置 GitHub 仓库 https://github.com/youoshin0614/rigol-ds2302a-mcp 到本机 Antigravity：

1. 将仓库克隆到合适目录（如 ~/rigol-ds2302a-mcp，Windows 下可用 $HOME\rigol-ds2302a-mcp）。
2. 在项目目录中使用 Python >= 3.11 创建虚拟环境 .venv，并安装项目及开发依赖（pip install -e ".[dev]"）。
3. 运行离线单元测试 pytest tests/test_unit.py -v，确认 10 项测试全部通过。
4. 询问或使用我提供的示波器 IP（示例：192.168.1.100），以【无损合并】方式将 rigol-ds2302a MCP Server 写入全局配置 ~/.gemini/config/mcp_config.json，务必保留我原有的其他 mcpServers 配置：
   - Windows 使用 <安装目录>\.venv\Scripts\python.exe
   - macOS/Linux 使用 <安装目录>/.venv/bin/python
   - args 设为 ["-m", "rigol_mcp.server"]
   - env 设置 RIGOL_HOST（示波器 IP）、RIGOL_PORT="5555"、RIGOL_TIMEOUT="5.0"、RIGOL_OUTPUT_DIR="<安装目录>/captures"
5. 将仓库中的 skills/rigol-ds2302a 整个目录复制到 ~/.gemini/config/skills/rigol-ds2302a。
6. 完成后汇总安装路径、配置内容与测试结果，并提醒我在 Antigravity 右上角 Additional Options (...) > MCP Servers 刷新/重载 MCP 服务；如果我已连接示波器，再调用 scope_info 验证真机连通性。
```

---

## 二、目录结构

```text
rigol-ds2302a-mcp/
├── .gitignore
├── LICENSE
├── pyproject.toml
├── README.md
├── mcp_config.example.json
├── skills/
│   └── rigol-ds2302a/
│       └── SKILL.md       # Antigravity 自动化测试操作规范 Skill
├── src/rigol_mcp/
│   ├── __init__.py
│   ├── client.py          # Raw TCP SCPI 客户端（RLock、自动重连、IEEE 488.2 解析、RAW 分块）
│   ├── analysis.py        # 电源纹波 Vpp/Vrms、Hann+抛物线插值 FFT、过冲振铃统计
│   └── server.py          # FastMCP 入口与 13 个 MCP Tools
└── tests/
    ├── test_unit.py       # 本地 Mock TCP Server 全量离线单元测试
    └── smoke_test.py      # 直连示波器的真机连通性自检脚本
```

---

## 三、手动安装与配置教程

### 1. 示波器网络前置准备
1. 使用网线将示波器接入与电脑同一局域网。
2. 在示波器面板进入 **`Utility` → `IO Setting` → `LAN`**，记录显示的 IP 地址（可开启 DHCP 或手动配置静态 IP）。
3. 确认当前没有其他上位机（如 Ultra Sigma 等）占用示波器的 TCP `5555` 端口（DS2302A 的 `5555` 端口同一时间仅支持单个活动连接）。

### 2. 安装 Python 环境与依赖（Python ≥ 3.11）

**Windows（PowerShell）**

```powershell
git clone https://github.com/youoshin0614/rigol-ds2302a-mcp.git
cd rigol-ds2302a-mcp
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

**macOS / Linux**

```bash
git clone https://github.com/youoshin0614/rigol-ds2302a-mcp.git
cd rigol-ds2302a-mcp
python3 -m venv .venv
./.venv/bin/python -m pip install -e ".[dev]"
```

### 3. 环境变量说明

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `RIGOL_HOST` | `192.168.1.100` | 示波器 IP 地址（请改为你的实际 IP） |
| `RIGOL_PORT` | `5555` | SCPI Raw TCP 端口 |
| `RIGOL_TIMEOUT` | `5.0` | Socket 超时时间（秒） |
| `RIGOL_OUTPUT_DIR` | `./captures` | 截图/波形/日志输出根目录（自动建 `YYYY-MM-DD/` 子目录） |
| `RIGOL_BATCH` | 空 | 可选，测试批次子目录名 |

### 4. 配置 Antigravity MCP

参考 [`mcp_config.example.json`](mcp_config.example.json)，将以下节点**合并**到 `~/.gemini/config/mcp_config.json`（请替换实际路径与示波器 IP；macOS/Linux 将 `python.exe` 路径改为 `.venv/bin/python`）：

```json
{
  "mcpServers": {
    "rigol-ds2302a": {
      "command": "/path/to/rigol-ds2302a-mcp/.venv/Scripts/python.exe",
      "args": [
        "-m",
        "rigol_mcp.server"
      ],
      "env": {
        "RIGOL_HOST": "192.168.1.100",
        "RIGOL_PORT": "5555",
        "RIGOL_TIMEOUT": "5.0",
        "RIGOL_OUTPUT_DIR": "/path/to/rigol-ds2302a-mcp/captures"
      }
    }
  }
}
```

#### 备选：`uv` 启动方式

如果本机已安装 [`uv`](https://docs.astral.sh/uv/)，也可直接用 `uv` 托管运行：

```json
{
  "mcpServers": {
    "rigol-ds2302a": {
      "command": "uv",
      "args": [
        "--directory",
        "/path/to/rigol-ds2302a-mcp",
        "run",
        "rigol-ds2302a-mcp"
      ],
      "env": {
        "RIGOL_HOST": "192.168.1.100",
        "RIGOL_PORT": "5555",
        "RIGOL_TIMEOUT": "5.0",
        "RIGOL_OUTPUT_DIR": "/path/to/rigol-ds2302a-mcp/captures"
      }
    }
  }
}
```

### 5. 安装配套 Antigravity Skill

将 `skills/rigol-ds2302a` 复制到全局 skills 目录，让 Agent 在调用工具时自动遵循 DS2302A 硬件约束与排查规范：

**Windows（PowerShell）**

```powershell
New-Item -ItemType Directory -Force "$env:USERPROFILE\.gemini\config\skills" | Out-Null
Copy-Item -Recurse -Force ".\skills\rigol-ds2302a" "$env:USERPROFILE\.gemini\config\skills\rigol-ds2302a"
```

**macOS / Linux**

```bash
mkdir -p ~/.gemini/config/skills
cp -r ./skills/rigol-ds2302a ~/.gemini/config/skills/rigol-ds2302a
```

配置完成后，在 Antigravity 右上角 **Additional Options (...) → MCP Servers** 中刷新/重载服务，即可看到 `rigol-ds2302a` 下的 13 个工具。

---

## 四、使用教程与典型实战场景

### 你可以直接这样对 AI 说话

1. **连通性检测**
   > *“连接示波器，读取 `*IDN?` 信息并截一张当前屏幕图给我看。”*
2. **基础波形配置与测量**
   > *“把 CH1 设成 10X 探头、DC 耦合、1V/div、时基 200us/div，边沿触发设在 CH1 上升沿 1.5V，然后读一下 VPP、VRMS、FREQ 和 PDUT。”*
3. **电源纹波与 FFT 主频定位**
   > *“对 CH1 执行一次电源纹波测试（1X 探头、20mV/div、2us/div），帮我分析 Vpp、Vrms 和前 3 个 FFT 主频峰值，保存截图和 CSV，测试完恢复原配置。”*
4. **深存储 RAW 波形导出**
   > *“用 RAW 深存储模式导出 CH1 的完整波形为 NPZ 文件，完成后把示波器恢复到 RUN 状态。”*
5. **长时间稳定性轮询与 PASS/FAIL 验收**
   > *“每隔 1 秒轮询 CH1 的 VPP 和 FREQ，连续采集 20 次并保存 CSV；同时按 VPP ≤ 50mV、FREQ 在 490kHz~510kHz 范围内做阈值判定，输出测试报告。”*

### 13 个 MCP Tools 速查表

#### 1. 基础连接与透传

| Tool | 说明 | 关键参数 |
| --- | --- | --- |
| `scope_info` | 查询 `*IDN?` 并返回当前 TCP 连接信息 | 无 |
| `scpi_command` | 发送单条 SCPI 指令（自动识别查询/写入） | `command`, `wait_opc=True` |
| `scpi_batch` | 顺序执行多条 SCPI 指令并逐条返回结果 | `commands` |
| `scope_run_control` | 采集控制：`RUN` / `STOP` / `SINGLE` / `AUTO` | `action` |

#### 2. 通道与触发配置

| Tool | 说明 | 关键参数 |
| --- | --- | --- |
| `configure_channel` | 按安全顺序（`DISP→PROB→COUP→BWL→SCAL→OFFS`）配置通道 | `channel`, `scale_v`, `offset_v=0.0`, `coupling="DC"`, `bw_limit_20m=False`, `probe_ratio=1.0`, `display=True` |
| `configure_timebase` | 设置水平时基与触发偏移 | `scale_s`, `offset_s=0.0` |
| `configure_edge_trigger` | 设置边沿触发源、电平、边沿与扫描模式 | `source`, `level_v`, `slope="POS"`, `sweep="AUTO"` |

#### 3. 自动化测量与纹波分析

| Tool | 说明 | 关键参数 |
| --- | --- | --- |
| `measure_items` | 批量读取自动测量项（`9.9E37` 等无效值自动映射为 `None`） | `channel`, `items` |
| `analyze_power_ripple` | 切至 AC 耦合 + 20MHz 限宽采集波形，计算 Vpp/Vrms、Top-3 FFT 峰值及过冲振铃统计 | `channel=1`, `probe_ratio=1.0`, `timebase_s=2e-6`, `scale_v=0.02`, `save_artifacts=True`, `mode="NORM"`, `restore_state=False`, `batch=None` |

#### 4. 波形与截图存储

| Tool | 说明 | 关键参数 |
| --- | --- | --- |
| `capture_screenshot` | 通过 `:DISP:DATA?` 获取 BMP 并无损转为 PNG 保存 | `filename`, `batch=None` |
| `dump_waveform` | 读取 `NORM` 或分块 `RAW`（≤250k 点/块）波形，导出换算后的 `time_s`/`voltage_v` | `channel`, `filename`, `mode="NORM"`, `format="csv"`, `batch=None` |

#### 5. 自动化测试辅助

| Tool | 说明 | 关键参数 |
| --- | --- | --- |
| `poll_measurements` | 按固定间隔连续轮询测量项，实时流式写入 CSV 并返回统计摘要 | `channel`, `items`, `interval_s=1.0`, `count=10`, `csv_filename="poll_log.csv"`, `batch=None` |
| `check_thresholds` | 对当前测量值执行上下限阈值判定，返回总体 `PASS`/`FAIL` 报告 | `channel`, `rules` |

### 硬件约束与排错指南

- **仅支持 2 通道**：DS2302A 只支持 `channel=1`（`CHAN1`）和 `channel=2`（`CHAN2`）。
- **DS2000A 测量语法**：必须使用 `:MEAS:<ITEM>? CHAN<n>`（如 `:MEAS:VPP? CHAN1`），切勿手动透传 DS1000Z 的 `:MEAS:ITEM? VPP,CHAN1` 语法，以免部分固件 `5555` 端口挂起。
- **`5555` 单连接限制**：若 TCP 可连通但 `*IDN?` 超时，请先关闭其他上位机并重启示波器 LAN 或设备。
- **测量返回 `None`（`9.9E37`）**：说明信号超量程、屏幕未包含完整周期、通道未打开或触发未锁定，请先调整 `scale_v` / `offset_v` / `scale_s` / 触发方式后再重试。
- **`RAW` 模式会暂停采样**：`mode="RAW"` 会先发送 `:STOP` 再分块拉取深存储数据；如需继续实时刷新，调用 `scope_run_control("RUN")`。
- **电源纹波测量建议**：优先使用 `1X` 探头 + 短接地弹簧，减少长鳄鱼夹地线引入的开关振铃与环境辐射噪声。

---

## 五、测试验证

### 离线单元测试（无需连接真机）

使用内置 Mock TCP Server 覆盖协议解析、IEEE 488.2 二进制块尾随换行清理、自动重连、600k 点 RAW 分块拼接、FFT 精度、截图/波形存储、轮询与阈值判定：

```powershell
# Windows
.\.venv\Scripts\pytest.exe tests\test_unit.py -v

# macOS / Linux
./.venv/bin/pytest tests/test_unit.py -v
```

### 真机连通性自检

```powershell
# Windows PowerShell
$env:RIGOL_HOST = "192.168.1.100"
.\.venv\Scripts\python.exe tests\smoke_test.py

# macOS / Linux
RIGOL_HOST=192.168.1.100 ./.venv/bin/python tests/smoke_test.py
```

---

## License

[MIT](LICENSE)
