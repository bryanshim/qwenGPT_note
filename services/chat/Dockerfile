FROM python:3.11-slim
ENV PYTHONUNBUFFERED=1
WORKDIR /app
# 로그인 사용자 정보를 MariaDB/MySQL에 저장할 때만 쓰는 드라이버입니다.
RUN pip install --no-cache-dir "PyMySQL>=1.1,<2"
COPY server.py rag.py auth.py index.html app.js docs.html docs.js markdown.js style.css session.js auth.css login.html signup.html admin.html gpu.html ./
EXPOSE 3000
CMD ["python", "server.py"]
