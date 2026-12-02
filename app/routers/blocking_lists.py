from fastapi import APIRouter,Depends,Form,HTTPException,Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session
import json

from app.config import Settings,get_settings
from app.db import get_db
from app.security import require_operator,validate_csrf,get_or_create_csrf
from app.services.blocking_lists import BlockingListService
from app.models_blocking_lists import BlockingList
from app.services.blocking_queue import BlockingQueueService
from app.time_utils import register_datetime_filters

router=APIRouter()
templates=register_datetime_filters(Jinja2Templates(directory='app/templates'))
LABELS={'pending':'Ожидает проверки','checking':'Проверяется','ready':'Готово к блокировке','ambiguous':'Выберите запись',
        'not_found':'Не найдено','error':'Ошибка проверки','duplicate':'Повтор','queued':'В очереди'}

def owned(request,settings,db,list_id):
    user=require_operator(request)
    service=BlockingListService(settings,db)
    try:row=service.get(list_id,user.username,user.role=='admin')
    except LookupError as exc:raise HTTPException(404,str(exc)) from None
    return user,service,row

def context(request,settings,db,list_id,error=''):
    user,service,row=owned(request,settings,db,list_id)
    items=service.items(list_id);poll=row.status=='analyzing'
    for item in items:
        item.snapshot=json.loads(item.snapshot_json)
        item.candidates=json.loads(item.candidates_json)
        item.result=BlockingQueueService(settings,db).view(item.operation_id) if item.operation_id else None
        if item.result:
            poll |= any(target and target.status=='pending' for target in [item.result.ad,item.result.zimbra])
    return dict(user=user,csrf=get_or_create_csrf(request),batch=row,items=items,error=error,poll=poll,
        labels=LABELS,checked=sum(i.status not in {'pending','checking'} for i in items),
        ready=sum(i.status=='ready' for i in items),dry_run=settings.dry_run,
        has_choices=any(i.status in {'ambiguous','error'} and i.candidates for i in items))

@router.post('/blocking-lists')
def create_list(request:Request,text:str=Form(...),csrf:str=Form(...),settings:Settings=Depends(get_settings),db:Session=Depends(get_db)):
    user=require_operator(request);validate_csrf(request,csrf)
    try:row=BlockingListService(settings,db).create(text,user.username)
    except ValueError as exc:
        return templates.TemplateResponse(request,'blocking.html',dict(user=user,csrf=get_or_create_csrf(request),
            query='',rows=[],card=None,result=None,error=str(exc),dry_run=settings.dry_run,list_text=text),status_code=400)
    return RedirectResponse('/blocking-lists/'+row.id,status_code=303)

@router.get('/blocking-lists')
def recent_lists(request:Request,settings:Settings=Depends(get_settings),db:Session=Depends(get_db)):
    user=require_operator(request)
    query=select(BlockingList)
    if user.role!='admin':query=query.where(BlockingList.operator==user.username)
    rows=list(db.scalars(query.order_by(BlockingList.created_at.desc()).limit(30)))
    return templates.TemplateResponse(request,'blocking_lists.html',dict(user=user,csrf=get_or_create_csrf(request),lists=rows))

@router.get('/blocking-lists/{list_id}')
def list_page(list_id:str,request:Request,settings:Settings=Depends(get_settings),db:Session=Depends(get_db)):
    return templates.TemplateResponse(request,'blocking_list.html',context(request,settings,db,list_id))

@router.post('/blocking-lists/{list_id}/choose')
def choose_list(list_id:str,request:Request,revision:int=Form(...),choices:list[str]=Form([]),csrf:str=Form(...),
        settings:Settings=Depends(get_settings),db:Session=Depends(get_db)):
    _user,service,row=owned(request,settings,db,list_id);validate_csrf(request,csrf)
    try:service.choose(row,choices,revision)
    except (ValueError,TypeError) as exc:
        db.rollback()
        return templates.TemplateResponse(request,'blocking_list.html',context(request,settings,db,list_id,str(exc)),status_code=400)
    return RedirectResponse('/blocking-lists/'+row.id,status_code=303)

@router.post('/blocking-lists/{list_id}/recheck')
def recheck_list(list_id:str,request:Request,revision:int=Form(...),csrf:str=Form(...),
        settings:Settings=Depends(get_settings),db:Session=Depends(get_db)):
    _user,service,row=owned(request,settings,db,list_id);validate_csrf(request,csrf)
    try:service.recheck(row,revision)
    except ValueError as exc:
        db.rollback()
        return templates.TemplateResponse(request,'blocking_list.html',context(request,settings,db,list_id,str(exc)),status_code=400)
    return RedirectResponse('/blocking-lists/'+row.id,status_code=303)

@router.post('/blocking-lists/{list_id}/queue')
def queue_list(list_id:str,request:Request,revision:int=Form(...),selected_ids:list[int]=Form([]),csrf:str=Form(...),
        settings:Settings=Depends(get_settings),db:Session=Depends(get_db)):
    user,service,row=owned(request,settings,db,list_id);validate_csrf(request,csrf)
    try:service.enqueue(row,selected_ids,revision,user.username)
    except ValueError as exc:
        db.rollback()
        return templates.TemplateResponse(request,'blocking_list.html',context(request,settings,db,list_id,str(exc)),status_code=400)
    return RedirectResponse('/blocking-lists/'+row.id,status_code=303)
