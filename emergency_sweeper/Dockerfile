FROM worker_node-worker:latest

WORKDIR /emergency

# Copy sweeper scripts into isolated directory
COPY . /emergency/

RUN sed -i 's/\r$//' /emergency/entrypoint.sh && \
    chmod +x /emergency/entrypoint.sh && \
    mkdir -p /emergency/SLOTS /emergency/tmp /emergency/logs

ENTRYPOINT ["/emergency/entrypoint.sh"]
CMD ["--daemon"]

