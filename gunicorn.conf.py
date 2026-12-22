# One worker keeps existing in-memory caches, lock and history semantics shared.
# Threads let individual requests enter while another request awaits the source.
workers = 1
worker_class = "gthread"
threads = 6
