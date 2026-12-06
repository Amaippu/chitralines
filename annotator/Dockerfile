FROM python:3.9-slim

# Set the working directory
WORKDIR /app

# Install requirements directly
RUN pip install --no-cache-dir fastapi uvicorn

# Copy the server and static files
COPY server.py add_user.py ./
ENV ANNOTATOR_DB=/app/data/annotator.db
COPY static /app/static

# Expose the port the app runs on
EXPOSE 8000

# We'll create a default directory for images inside the container
RUN mkdir -p /app/images /app/data

# Mount a volume at /app/data so the users/stats DB survives container rebuilds
VOLUME /app/data

# Command to run the annotator
CMD ["python", "server.py", "--dir", "/app/images", "--db", "/app/data/annotator.db", "--port", "8000"]
