# Use a lightweight official Python image
FROM python:3.10-slim

# Set working directory
WORKDIR /doctor-performance

# Install system dependencies required by Daphne/Twisted wheels
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Copy the doctor app requirements and install dependencies
COPY requirements-doctor.txt .
RUN pip install --upgrade pip setuptools wheel && \
    pip install --no-cache-dir -r requirements-doctor.txt

# Copy Django project and scripts
COPY . /doctor-performance
COPY scripts /scripts

# Ensure run scripts are executable
RUN chmod +x /scripts/*.sh

# Expose the Django app port used by nginx upstream
EXPOSE 8333

# Start Django server
CMD ["/scripts/run.sh"]
