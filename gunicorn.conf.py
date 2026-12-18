import multiprocessing

bind = "0.0.0.0:8000"
workers = multiprocessing.cpu_count() * 2 + 1

# Admin product imports (Product/services/product_import) check and apply a
# ~40-60 MB Excel + images zip inside one request: about 10 s locally for the
# 205-SKU batch, more on the server. The default 30 s would kill the worker
# mid-request. 120 s leaves headroom; nginx must allow the same for /admin
# (proxy_read_timeout, default 60 s) and client_max_body_size >= the zip.
timeout = 120
# A deploy/restart waits this long for running requests: an apply that is
# killed mid-way rolls its transaction back but leaves the files it already
# wrote, so let it finish.
graceful_timeout = 120

# gunicorn >= 25 opens a control socket under $HOME/.gunicorn. The container user
# (elw-user, created with --no-create-home) has no writable home, which logged
# "Control server error: Permission denied" at every boot. We do not use it.
control_socket_disable = True
