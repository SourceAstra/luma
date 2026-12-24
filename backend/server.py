"""寻知 Luma 命令行启动入口。"""

from __future__ import annotations

import argparse
from pathlib import Path

import uvicorn

from kb_app import create_kb_app


def main() -> None:
    parser = argparse.ArgumentParser(description="寻知 Luma — 纯粹本地知识库检索平台")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（填 0.0.0.0 将自动强制开启登录门禁）")
    parser.add_argument("--port", type=int, default=8787, help="监听端口")
    parser.add_argument("--data-dir", default="", help="数据目录（默认 ./.data）")
    parser.add_argument("--trust-proxy", action="store_true", help="允许从 X-Forwarded-For 读取客户端 IP")
    args = parser.parse_args()

    force_auth = args.host not in ("127.0.0.1", "localhost", "::1")
    app = create_kb_app(
        data_root=Path(args.data_dir) if args.data_dir else None,
        force_auth=force_auth,
        trust_proxy=args.trust_proxy,
    )
    mode = "安全门禁已强制开启（初始账号 admin / luma123456）" if force_auth else "本机免登模式"
    print(f"寻知 Luma running at http://{args.host}:{args.port}/  [{mode}]")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
