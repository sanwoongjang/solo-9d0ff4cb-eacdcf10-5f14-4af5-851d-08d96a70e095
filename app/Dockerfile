FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# 样例盘放在独立卷里,保证容器内 fallocate 打洞受支持
ENV IMAGE_PATH=/data/disk.img
VOLUME ["/data"]

EXPOSE 8000

# 仅当镜像不存在时生成样例盘(容器重启不覆盖已有数据),随后用 waitress 起服务
CMD ["sh", "-c", "test -f \"$IMAGE_PATH\" || python make_sample_image.py --path \"$IMAGE_PATH\"; exec python -m waitress --host=0.0.0.0 --port=8000 app:app"]
