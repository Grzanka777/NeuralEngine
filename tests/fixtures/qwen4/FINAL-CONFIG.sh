#!/bin/sh
exec /home/grzanka/build/llama-b12981/build/bin/llama-server -m /models/gguf/qwen4-35b-a3b/UD-Q4_K_XL/Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf --host 127.0.0.1 --port 18086 -dev Vulkan0 -ngl 99 -c 131072 -b 2048 -ub 1024 -fa on --jinja --parallel 1 --reasoning off --spec-type draft-mtp --spec-draft-n-max 2 -lm mmap -lzm on --cache-ram 0 --ctx-checkpoints 0 -ctk q8_0 -ctv q8_0 -lv 4
