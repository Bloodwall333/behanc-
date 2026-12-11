"""BEHANC daily observed-message glass card v6.27.68."""

def install(app,service):
    from .runtime import install as _install
    return _install(app,service)

__all__=['install']
