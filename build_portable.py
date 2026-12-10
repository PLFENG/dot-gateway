# -*- coding: utf-8 -*-
"""构建 Dot Gateway 内嵌便携分发包（新设备/新路径/新系统直接可用）。

产物: dist/DotGatewayPortable/
  dot_agent_gateway.py           网关主程序
  gateway_config.json            干净模板：相对路径、新 device_id/api_key、无本机凭证
  sentinel_body.txt              sentinel 指纹模板（首次导入凭证后由浏览器重采覆盖）
  cookies.txt / jwt_current.txt  空占位（首次导入 AT 后写入）
  start.bat / 启动Dot网关桌面端.bat   %~dp0 相对启动
  runtime/python/                便携 Python 3.11 + websocket/docx/pypdf/lxml
  runtime/msvcp140.dll 等         VC++ 运行库（新系统免安装）
  dot-gateway-desktop/           Electron 应用（内嵌 electron.exe）

用法: python build_portable.py [--clean]
  --clean  强制重建 runtime 与配置（会清掉已导入的凭证）
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import urllib.request
import uuid
import zipfile

BASE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(BASE, "dist", "DotGatewayPortable")
PY_VER = "3.11.9"
PY_URL = "https://www.python.org/ftp/python/%s/python-%s-embed-amd64.zip" % (PY_VER, PY_VER)
# 目标固定 cp311 / win_amd64，避免宿主 python 版本污染 wheel 架构
WHEELS = {
    "websocket-client": "1.8.0",
    "python-docx": "1.1.2",
    "lxml": "5.3.0",
    "typing_extensions": "4.12.2",
    "pypdf": "5.1.0",
}
PROXY = os.environ.get("HTTPS_PROXY") or ""
PY_EXE = os.path.join(OUT, "runtime", "python", "python.exe")
VC_DLLS = ("msvcp140.dll", "vcruntime140.dll", "vcruntime140_1.dll")
SYS32 = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "System32")


def log(*a):
    print("[build]", *a, flush=True)


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download(url, dest):
    log("下载", url)
    handlers = []
    if PROXY:
        handlers.append(urllib.request.ProxyHandler({"https": PROXY, "http": PROXY}))
    opener = urllib.request.build_opener(*handlers)
    with opener.open(url, timeout=180) as r, open(dest, "wb") as f:
        shutil.copyfileobj(r, f)
    log("完成", os.path.basename(dest), os.path.getsize(dest), "bytes")


def pip_download_target(dest_dir):
    """用当前 python 的 pip，下载目标 cp311/win_amd64 的 wheel（含传递依赖）。"""
    os.makedirs(dest_dir, exist_ok=True)
    cmd = [sys.executable, "-m", "pip", "download", "--no-deps",
           "--only-binary=:all:", "--python-version", "311",
           "--implementation", "cp", "--abi", "cp311", "--platform", "win_amd64",
           "-d", dest_dir]
    for pkg, ver in WHEELS.items():
        cmd.append("%s==%s" % (pkg, ver))
    env = dict(os.environ)
    if PROXY:
        env["HTTPS_PROXY"] = PROXY
        env["HTTP_PROXY"] = PROXY
    log("pip 下载目标 wheel", list(WHEELS))
    subprocess.check_call(cmd, env=env)
    return [os.path.join(dest_dir, f) for f in os.listdir(dest_dir) if f.endswith(".whl")]


def setup_python(force=False):
    py_dir = os.path.join(OUT, "runtime", "python")
    if not force and os.path.isfile(PY_EXE):
        test = subprocess.run([PY_EXE, "-c", "import websocket, docx, pypdf; print('runtime-ok')"],
                              capture_output=True, text=True)
        if test.returncode == 0 and "runtime-ok" in test.stdout:
            log("复用已校验的便携 Python", PY_EXE)
            return
    log("搭建便携 Python（首次需下载，约 11MB）")
    if os.path.isdir(py_dir):
        shutil.rmtree(py_dir)
    os.makedirs(py_dir, exist_ok=True)
    zpath = os.path.join(py_dir, "..", "python-embed.zip")
    if not os.path.isfile(zpath):
        download(PY_URL, zpath)
    with zipfile.ZipFile(zpath) as z:
        z.extractall(py_dir)
    os.remove(zpath)
    # embed 版默认不加载 site-packages；改写 _pth 打开
    for pth in os.listdir(py_dir):
        if pth.endswith("._pth"):
            with open(os.path.join(py_dir, pth), "w", encoding="utf-8", newline="\n") as f:
                f.write("python311.zip\n.\nLib\\site-packages\nimport site\n")
    site_pkgs = os.path.join(py_dir, "Lib", "site-packages")
    os.makedirs(site_pkgs, exist_ok=True)
    wheels_dir = os.path.join(OUT, "runtime", "_wheels")
    wheels = pip_download_target(wheels_dir)
    for whl in wheels:
        log("解包", os.path.basename(whl))
        with zipfile.ZipFile(whl) as z:
            z.extractall(site_pkgs)
    shutil.rmtree(wheels_dir, ignore_errors=True)
    out = subprocess.check_output(
        [PY_EXE, "-c", "import sys, websocket, docx, pypdf, ssl, json, uuid; "
                        "print('py-ok', sys.version.split()[0], websocket.__version__, pypdf.__version__)"],
        text=True)
    log("运行时自检:", out.strip())


def copy_vcruntime():
    """把 VC++ 运行库放进包内，新系统无需装 Visual C++ Redistributable。"""
    log("内嵌 VC++ 运行库")
    for app_dir in (os.path.join(OUT, "runtime", "python"),
                    os.path.join(OUT, "dot-gateway-desktop", "node_modules", "electron", "dist")):
        if not os.path.isdir(app_dir):
            continue
        for dll in VC_DLLS:
            src = os.path.join(SYS32, dll)
            if os.path.isfile(src):
                shutil.copy2(src, os.path.join(app_dir, dll))


def build_config(force=False):
    path = os.path.join(OUT, "gateway_config.json")
    if os.path.isfile(path) and not force:
        log("保留已有 gateway_config.json（已导入的凭证不覆盖）")
        return
    log("生成干净配置模板（相对路径 / 新 device_id / 新 api_key）")
    cfg = {
        "listen": "127.0.0.1:8765",
        "upstream": "https://chatgpt.com",
        "room": "",
        "account_id": "",
        "device_id": str(uuid.uuid4()),
        "cookies": "cookies.txt",
        "token_file": "jwt_current.txt",
        "sentinel_body": "sentinel_body.txt",
        "proxy": "",
        "api_key": "dot_" + uuid.uuid4().hex,
        "default_wait_seconds": 90,
        "quiet_seconds": 4,
        "max_steps": 0,
        "agent_wait_seconds": 60,
        "agent_backend": "webdot",
        "max_read_bytes": 1048576,
        "max_write_bytes": 4194304,
        "allow_shell": True,
        "allow_roots": ["*"],
        "backend_model": "",
        "aeon_enabled": True,
        "aeon_model": "gpt-6.2-sol",
        "aeon_effort": "medium",
        "aeon_max_steps": 0,
        "aeon_timeout": 1800,
        "aeon_tries": 5,
        "webdot_enabled": True,
        "webdot_model": "gpt-6.2-sol",
        "webdot_effort": "medium",
        "webdot_max_steps": 0,
        "webdot_timeout": 1800,
        "webdot_tries": 3,
        "skills_dirs": [],
        "mcp_servers": {},
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def copy_app():
    log("复制 Electron 应用（约 375MB，可能几十秒）")
    src = os.path.join(BASE, "dot-gateway-desktop")
    dst = os.path.join(OUT, "dot-gateway-desktop")
    os.makedirs(dst, exist_ok=True)
    cmd = ["robocopy", src, dst, "/MIR", "/NFL", "/NDL", "/NJH", "/NJS", "/NP",
           "/XD", "dev-tests"]
    rc = subprocess.run(cmd).returncode
    if rc >= 8:
        raise RuntimeError("robocopy 失败，退出码 %s" % rc)
    # sentinel 模板：首次导入凭证后由客户端重采覆盖，这里只放空占位避免带出本机指纹
    with open(os.path.join(OUT, "sentinel_body.txt"), "w", encoding="utf-8") as f:
        f.write("")
    for name in ("dot_agent_gateway.py",):
        shutil.copy2(os.path.join(BASE, name), os.path.join(OUT, name))
    log("网关脚本 sha256", sha256(os.path.join(OUT, "dot_agent_gateway.py"))[:16])


BAT = r"""@echo off
rem Dot Gateway 便携版启动器（可整体复制到任意路径/任意新设备）
cd /d "%~dp0"
set "PY=%~dp0runtime\python\python.exe"
set "ELEC=%~dp0dot-gateway-desktop\node_modules\electron\dist\electron.exe"
if not exist "%PY%" (
  echo [错误] 缺少内置 Python: %PY%
  pause
  exit /b 1
)
if not exist "%ELEC%" (
  echo [错误] 缺少内置 Electron: %ELEC%
  pause
  exit /b 1
)
rem 前置自检：仅校验内嵌运行时，不触发任何联网/登录
"%PY%" -c "import websocket, docx, pypdf" >nul 2>nul
if errorlevel 1 (
  echo [错误] 内置 Python 依赖不完整，请重新解包分发包
  pause
  exit /b 1
)
start "" "%ELEC%" "%~dp0dot-gateway-desktop"
"""

HEADLESS_BAT = r"""@echo off
rem 仅启动网关（无界面），适合服务器/后台场景
cd /d "%~dp0"
set "PY=%~dp0runtime\python\python.exe"
if not exist "%PY%" (
  echo [错误] 缺少内置 Python: %PY%
  pause
  exit /b 1
)
"%PY%" dot_agent_gateway.py --config gateway_config.json
pause
"""

README = """Dot Gateway 便携版 使用说明
================================

【启动】
  双击「启动Dot网关桌面端.bat」。整个文件夹可放在任意磁盘/任意路径，
  复制到新电脑也能直接运行（内置 Python/依赖库/Electron/VC++ 运行库，
  无需安装 Python、Node、VC++ Redistributable）。

  纯后台模式：双击「仅启动网关.bat」，不打开桌面界面，适合挂机。

【首次使用】
  1. 打开界面右上角「设置」页
  2. 在「订阅凭证导入」中粘贴网页版 AccessToken（或 Cookie），点击导入
  3. 网关自动拉取账号、房间、套餐与可用模型，写入本目录 jwt_current.txt / gateway_config.json
  4. sentinel_body.txt 为指纹模板占位，导入凭证后在浏览器端重采并覆盖本文件
  5. 回到「概览」，模型列表即为当前账号可用模型

【默认配置】
  监听 127.0.0.1:8765，API Key 见 gateway_config.json 的 api_key 字段
  兼容 OpenAI: POST /v1/chat/completions 与 Anthropic: POST /v1/messages
  支持 -agent 后缀模型调用本机工具（文件读写/进程/命令行/技能/MCP）

【可选配置】
  gateway_config.json:
    proxy       业务代理地址，如 http://127.0.0.1:7897（默认空=直连）
    mcp_servers MCP 服务器表（默认空，本机需自备对应命令，如 npx）
    skills_dirs 技能目录（默认空则扫描 ~/.qoder 等常见位置）

【日志】
  gateway.log（本目录下），界面「概览」页也可直接查看尾部。

【换设备注意】
  凭证（jwt_current.txt / cookies.txt）不随包分发；新设备需各自导入自己的凭证。
  device_id 与 api_key 在首次构建时随机生成，同一包复制到多台设备会相同，
  如需区分可在各设备 gateway_config.json 中单独修改。
"""


def write_launcher():
    log("写入启动器与使用说明")
    for name, body in (("启动Dot网关桌面端.bat", BAT), ("仅启动网关.bat", HEADLESS_BAT)):
        with open(os.path.join(OUT, name), "w", encoding="gbk", newline="\r\n") as f:
            f.write(body)
    with open(os.path.join(OUT, "使用说明.txt"), "w", encoding="utf-8-sig", newline="\r\n") as f:
        f.write(README)
    for name in ("cookies.txt", "jwt_current.txt"):
        p = os.path.join(OUT, name)
        if not os.path.isfile(p):
            with open(p, "w", encoding="utf-8") as f:
                f.write("")


def verify():
    """P2 就绪验证：结构 + 内嵌运行时 + 无凭证泄露。"""
    log("=== P2 验证 ===")
    required = ["dot_agent_gateway.py", "gateway_config.json", "sentinel_body.txt",
                "启动Dot网关桌面端.bat", "仅启动网关.bat", "使用说明.txt",
                os.path.join("runtime", "python", "python.exe"),
                os.path.join("dot-gateway-desktop", "node_modules", "electron", "dist", "electron.exe")]
    for r in required:
        p = os.path.join(OUT, r)
        assert os.path.isfile(p), "缺文件: " + r
        log("OK", r, "%.1fMB" % (os.path.getsize(p) / 1048576.0))
    # 配置无绝对路径、无凭证
    with open(os.path.join(OUT, "gateway_config.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    bad = []
    for k in ("cookies", "token_file", "sentinel_body"):
        v = str(cfg.get(k, ""))
        if os.path.isabs(v) or ("Users" in v) or ("WorkBuddy" in v):
            bad.append("%s=%s" % (k, v))
    for k in ("room", "account_id"):
        if cfg.get(k):
            bad.append("%s=%s" % (k, cfg[k]))
    if cfg.get("mcp_servers") or cfg.get("skills_dirs"):
        bad.append("mcp/skills 非空")
    assert not bad, "配置残留本机路径/凭证: " + "; ".join(bad)
    log("OK 配置无本机路径/凭证/绝对路径")
    # 内嵌运行时自检
    out = subprocess.check_output(
        [PY_EXE, "-c", "import websocket, docx, pypdf, lxml; print('SELFCHECK-OK')"],
        text=True, cwd=OUT)
    assert "SELFCHECK-OK" in out, out
    log("OK 内嵌运行时自检", out.strip())
    # sentinel 模板为空（不含本机指纹）
    assert os.path.getsize(os.path.join(OUT, "sentinel_body.txt")) == 0, "sentinel 模板非空"
    log("OK sentinel 模板为空占位（首次导入后重采）")
    total = 0
    for root, _dirs, files in os.walk(OUT):
        for fn in files:
            total += os.path.getsize(os.path.join(root, fn))
    log("P2 全部通过，包总大小 %.0f MB" % (total / 1048576.0))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--clean", action="store_true", help="强制重建 runtime 与配置")
    args = ap.parse_args()
    os.makedirs(OUT, exist_ok=True)
    copy_app()
    setup_python(force=args.clean)
    build_config(force=args.clean)
    copy_vcruntime()
    write_launcher()
    verify()


if __name__ == "__main__":
    main()
