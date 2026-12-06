docker build -t annotator-app .
docker push annotator-app

# 1. Stop and remove the old container

docker stop annotator 2>/dev/null || true
docker rm annotator 2>/dev/null || true

# 2. Run with your user home directory ($HOME) path

docker run -d \
 --name annotator \
 --restart unless-stopped \
 -p 8000:8000 \
 -v "$HOME/data/cubicasa5k:/app/images" \
 manav108/annotator-app:latest

# 3. Check logs

docker logs -f annotator
