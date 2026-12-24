@echo off
rem Starts the local TensorFold server for the "rtx_5080_tensorfold" profile (native Windows build).
rem Build and model live in C:\Users\AI\tf-win; stop the server with Ctrl+C. Unload any Ollama model first (VRAM).
set TF_HOME=C:\Users\AI\tf-win
"%TF_HOME%\src\TensorFold-1.4.8\zig-out\native\bin\tensorfold-native.exe" serve "%TF_HOME%\models\qwen35-9b-mlx-4bit" --name qwen35-9b --context 16384 --parallel 1 --temperature 0 --no-thinking --port 8090 --host 127.0.0.1
