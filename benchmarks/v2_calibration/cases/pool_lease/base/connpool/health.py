class HealthCheckError(RuntimeError):
    pass


class HealthChecker:
    def ping(self, conn) -> bool:
        return not conn.closed and not conn.dirty
