"""BEHANC v6.28.50: signature-aware automation delegation.

Never call a publisher twice after a TypeError. Preserve the scheduler gate
when adapting a legacy publisher without the ``scheduled`` parameter.
"""
import inspect

class UnsupportedPublicationSignature(TypeError):
    pass


def _prepare(function, owner, args, kwargs):
    sig = inspect.signature(function)
    params = sig.parameters
    positional = [p for p in params.values() if p.kind in
                  (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]
    bound = getattr(function, '__self__', None) is not None
    values = list(args)
    if bound:
        if values and values[0] is owner:
            values.pop(0)
    elif positional and positional[0].name in ('self','owner'):
        if not values or values[0] is not owner:
            values.insert(0,owner)
    elif values and values[0] is owner:
        values.pop(0)
    accepts_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    # Build mapping of explicitly named arguments to support positional signatures.
    try:
        partial = sig.bind_partial(*values, **{k:v for k,v in kwargs.items() if k in params})
    except TypeError as exc:
        raise UnsupportedPublicationSignature('binding: positional conflict') from exc
    return sig, params, values, accepts_kw, partial.arguments


async def dispatch(function, owner, *args, **kwargs):
    # Inspect BEFORE publishing. A TypeError inside a publisher may be after
    # a Telegram send, so never catch that TypeError and invoke again.
    kwargs=dict(kwargs)
    sig, params, values, accepts_kw, arguments = _prepare(function,owner,args,kwargs)
    if not accepts_kw and 'prefer_visual' not in params:
        kwargs.pop('prefer_visual', None)  # BEHANC_RESPONSIVE_62852
    if not accepts_kw and 'scheduled' not in params and 'scheduled' in kwargs:
        scheduled=kwargs.pop('scheduled')
        if scheduled:
            active=getattr(owner,'active',None)
            if not callable(active):
                raise UnsupportedPublicationSignature('scheduled gate absent: publication not invoked')
            chat_id=arguments.get('chat_id',arguments.get('cid',arguments.get('chat')))
            kind=arguments.get('kind')
            # Fallback for the supported two-positional-argument form.
            visible=list(values)
            if visible and visible[0] is owner: visible=visible[1:]
            if chat_id is None and visible: chat_id=visible[0]
            if kind is None and len(visible)>1: kind=visible[1]
            if chat_id is None or kind is None:
                raise UnsupportedPublicationSignature('scheduled identity missing: publication not invoked')
            permission=active(chat_id,kind,scheduled=True)
            if inspect.isawaitable(permission):permission=await permission
            if not permission:return False
    if not accepts_kw and 'difficulty' not in params and 'difficulty' in kwargs:
        difficulty=kwargs.pop('difficulty')
        if difficulty is not None:
            raise UnsupportedPublicationSignature('explicit quiz difficulty unsupported by legacy function')
    try:
        sig.bind(*values,**kwargs)
    except TypeError as exc:
        raise UnsupportedPublicationSignature('unsupported publication arguments') from exc
    result=function(*values,**kwargs)
    return await result if inspect.isawaitable(result) else result
