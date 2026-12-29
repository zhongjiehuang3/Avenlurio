#!/bin/bash
set -eu
umask 077
test "$(id -u)" = 0
venv=/opt/avenlurio-ip-certbot
case $(python3 -c 'import sys;print(sys.version_info.minor)') in 10) ver=5.11.0;;12) ver=5.12.1;;*) exit 2;;esac
if [ ! -x "$venv/bin/certbot" ];then
  python3 -m venv "$venv"
  "$venv/bin/pip" --isolated install -q --no-cache-dir --disable-pip-version-check --index-url https://pypi.org/simple --only-binary=:all: "certbot==$ver"
fi
"$venv/bin/certbot" --version
"$venv/bin/pip" check
"$venv/bin/certbot" --help all |grep -E 'ip-address|preferred-profile|--required-profile'|head -6
