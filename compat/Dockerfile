# 协议兼容层镜像（issue #9）：无状态纯转发 + 确定性变换，不落盘、不挂 sock
FROM python:3.15-slim
WORKDIR /app
COPY compat/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY live_requests.py conversation_monitor.py compat/compat_proxy.py compat/context_optimizer.py compat/dsh_prune.py compat/prefix_diag.py compat/cold_scheduler.py compat/scheduler_stream.py ./
EXPOSE 8400
CMD ["python", "compat_proxy.py"]
