from fastapi import APIRouter, HTTPException

from core.execution import DEFAULTS, load_config, save_config, remote_url

router=APIRouter(prefix='/api/execution',tags=['execution'])


@router.get('/config')
def config():return load_config()


@router.put('/config')
def update(value: dict):
    if set(value)-set(DEFAULTS):raise HTTPException(400,'未知执行设置字段')
    from api.jobs import queue
    try:
        from core.execution import validate
        previous=load_config();candidate=validate(value)
        resource_keys=('parallel_enabled','workers','cpu_threads','max_pending','max_media_mb','retention_hours')
        if queue.report()['active'] and any(previous[k]!=candidate[k] for k in resource_keys):
            raise HTTPException(409,'任务仍在运行，请完成/取消后修改计算资源和容量')
        return save_config(candidate)
    except ValueError as exc:raise HTTPException(400,str(exc)) from None


@router.post('/test')
def test(value: dict):
    from core.execution import validate
    from core.remote import capabilities,Unavailable
    try:
        result=capabilities(remote_url(validate(value)))
        from core.settings import load_settings
        from core.execution import nas_fingerprint
        local={str(i):nas_fingerprint(nas) for i,nas in enumerate(load_settings().get('nas_list',[]))}
        result['nas_match']=all(result.get('nas_sources',{}).get(k)==v for k,v in local.items())
        return {'online':True,**result}
    except (ValueError,Unavailable) as exc:raise HTTPException(400,str(exc)) from None