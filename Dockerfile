# Uma imagem para as duas funções; o comando escolhe.
#   coordenador: docker run -p 8000:8000 -e FARM_TOKEN=segredo render-farm
#   worker:      docker run -e FARM_TOKEN=segredo render-farm python -m worker --server http://IP:8000
FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends blender ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY coordinator ./coordinator
COPY worker ./worker
VOLUME /app/dados
EXPOSE 8000
CMD ["python", "-m", "coordinator", "--port", "8000", "--data", "dados"]
