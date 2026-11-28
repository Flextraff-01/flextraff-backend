#!/bin/bash
# Startup script for FlexTraff Backend (Railway runs this via the service start command)

echo "Starting FlexTraff Backend..."

# Set default port if not provided
export PORT=${PORT:-10000}

echo "Port set to: $PORT"
echo "Python path: $PYTHONPATH"

# Start the FastAPI application
exec uvicorn main:app --host 0.0.0.0 --port $PORT --workers 1