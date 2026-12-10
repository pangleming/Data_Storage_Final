#!/usr/bin/env bash
# 用法: ./run.sh <编号 1-4>
# 每人只跑自己那一份分片，断网/关机后重新执行同一条命令即可续爬。
set -euo pipefail

# 切到脚本所在目录（shared 根），保证相对路径一致
cd "$(dirname "$0")"

ID="${1:-}"
case "$ID" in
  1|2|3|4) ;;
  *) echo "用法: ./run.sh <编号 1-4>   例如: ./run.sh 1"; exit 1 ;;
esac

if [[ ! -x ".venv/bin/python" ]]; then
  echo "未找到虚拟环境 .venv，请先执行："
  echo "  python3 -m venv .venv"
  echo "  .venv/bin/pip install -r requirements.txt"
  exit 1
fi

# 统一 UTF-8，避免日志乱码
export PYTHONUTF8=1
export PYTHONIOENCODING=utf-8

exec .venv/bin/python -m scrapy crawl amazon_product \
  -a "asins_file=asins/asins_p${ID}.txt" \
  -s "JOBDIR=jobs/p${ID}" \
  -s CONCURRENT_REQUESTS=16 \
  -s CONCURRENT_REQUESTS_PER_DOMAIN=16 \
  -s DOWNLOAD_DELAY=0.4 \
  -s AUTOTHROTTLE_TARGET_CONCURRENCY=12 \
  -o "data/full/product/products_p${ID}.jsonl"
