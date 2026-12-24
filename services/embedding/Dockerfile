FROM python:3.11-slim

# CPU 빌드가 기본. GPU로 쓰려면 --build-arg TORCH_INDEX=https://download.pytorch.org/whl/cu121
ARG TORCH_INDEX=https://download.pytorch.org/whl/cpu
ENV PIP_NO_CACHE_DIR=1 \
    PYTHONUNBUFFERED=1 \
    HF_HOME=/models \
    TRANSFORMERS_VERBOSITY=error

WORKDIR /app
RUN pip install --index-url ${TORCH_INDEX} torch==2.5.1
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY app.py .

EXPOSE 8001
CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8001"]
