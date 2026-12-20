#!/usr/bin/env python3
"""兼容入口：转发到唯一打包脚本 package.sh（dpkg-deb 方式）。

旧的 `python3 tools/build_deb.py [输出目录]` 调用方式继续可用，
实际打包逻辑只在 ../package.sh 一份，避免副本漂移。
"""
import subprocess
import sys
from pathlib import Path

REAL = Path(__file__).resolve().parent.parent / 'package.sh'
sys.exit(subprocess.call(['bash', str(REAL)] + sys.argv[1:]))
