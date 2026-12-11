"""BEHANC Sentinel 6.28.51. Independent moderation, existing transport."""
def install(app, service):
    from .runtime import install as install_runtime
    return install_runtime(app, service)

__all__ = ['install']
