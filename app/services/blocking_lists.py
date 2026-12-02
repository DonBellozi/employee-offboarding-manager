"""One line per account/person: background preview, explicit selection, durable queue."""
import hashlib
import json
import logging
import re
import threading
import uuid
from datetime import timedelta

from sqlalchemy import select, update

from app.models import AuditLog, BlockingOperation, BlockingQueueItem, OperationStatus
from app.models_blocking_lists import BlockingList, BlockingListItem, utcnow
from app.services.blocking import BlockingService
from app.services.blocking_directory import BlockingDirectoryService, normalized

logger = logging.getLogger(__name__)
MAX_LINES = 200

def dump(value):
    return json.dumps(value,ensure_ascii=False,sort_keys=True)

def parse_lines(value, *, domain=''):
    if len(value)>110000:
        raise ValueError('Список слишком большой: не более 200 записей')
    lines=[]
    for line in value.splitlines():
        line=re.sub(r'^\s*(?:[-•]\s+|\d+[.)]\s+)','',line).strip()
        if not line:continue
        if len(line)>512:raise ValueError('В одной строке допускается до 512 символов')
        if '\\' in line and not any(c.isspace() for c in line):
            prefix,login=line.rsplit('\\',1)
            if not domain or normalized(prefix)!=normalized(domain):
                raise ValueError('Домен в строке не совпадает с подключённой AD. Укажите точный логин без доменного префикса')
            line=login
        if len(line)<2:raise ValueError('В каждой записи должно быть не менее двух символов')
        lines.append(line)
    if not lines or len(lines)>MAX_LINES:raise ValueError('Введите от 1 до 200 записей: одна запись в строке')
    return lines

class BlockingListService:
    _analysis_lock=threading.Lock()
    def __init__(self,settings,db):
        self.settings,self.db=settings,db
        self.blocking=BlockingService(settings,db)

    def get(self,list_id,actor,admin=False):
        row=self.db.get(BlockingList,list_id)
        if row is None or (row.operator!=actor and not admin):
            raise LookupError('Список блокировки не найден')
        return row

    def items(self,list_id):
        return list(self.db.scalars(select(BlockingListItem).where(
            BlockingListItem.list_id==list_id).order_by(BlockingListItem.line_number)))

    def create(self,text,actor):
        lines=parse_lines(text,domain=self.settings.ad_domain)
        row=BlockingList(id=uuid.uuid4().hex,operator=actor)
        self.db.add(row)
        seen={}
        for number,line in enumerate(lines,1):
            key=normalized(line)
            self.db.add(BlockingListItem(list_id=row.id,line_number=number,input_text=line,
                status='duplicate' if key in seen else 'pending',duplicate_line=seen.get(key)))
            seen.setdefault(key,number)
        self.db.add(AuditLog(actor=actor,action='blocking_list_created',target=row.id,result='analyzing',
            details=dump({'lines':len(lines)})))
        self.db.commit()
        return row

    def reference(self,record_id):
        record=self.blocking._record(record_id)
        mapping=self.blocking._mapping(record)
        data=[record.id,record.worker_key,record.source_id,record.fio,record.login,record.corporate_email]
        if mapping is not None:data += [mapping.ad_login,mapping.ad_object_guid,mapping.zimbra_email,mapping.zimbra_id]
        return hashlib.sha256(dump(data).encode()).hexdigest()

    def snapshot(self,record_id):
        before=self.reference(record_id)
        card=self.blocking.card(record_id,remember_itinvent=False,allow_manual_history=True,check_itinvent=False)
        self.db.expire_all()
        if before!=self.reference(record_id):raise ValueError('Сопоставление изменилось во время проверки. Повторите выбор')
        ad_id=card.ad_user.object_guid if card.ad_user is not None else card.ad_target_guid
        mail_id=card.zimbra.zimbra_id if card.zimbra is not None else card.zimbra_target_id
        ad_login=card.ad_user.username if card.ad_user is not None else card.effective_login
        email=card.zimbra.primary_email if card.zimbra is not None else card.zimbra_target_email
        if (ad_login or ad_id) and (not self.settings.ad_check_enabled or not ad_id):
            raise ValueError(card.ad_error or 'AD не подтвердила стабильный идентификатор. Повторите проверку или уточните сопоставление')
        if (email or mail_id) and (not self.settings.zimbra_check_enabled or not mail_id):
            raise ValueError(card.zimbra_error or 'Zimbra не подтвердила стабильный идентификатор. Повторите проверку или уточните сопоставление')
        if not ad_id and not mail_id:raise ValueError('Учётки не найдены; блокировать нечего')
        return dict(record_id=record_id,worker_key=card.worker_key,source_id=card.source_id,fio=card.fio,
            ad_login=ad_login,ad_guid=ad_id,email=email,zimbra_id=mail_id,reference=before,dry_run=self.settings.dry_run,
            ad_name=card.ad_user.display_name if card.ad_user is not None else '',
            ad_state=('Включена' if card.ad_user.is_enabled else 'Заблокирована') if card.ad_user else 'Не подтверждена' if ad_id else 'Отсутствует',
            mail_state=card.zimbra_status_label if card.zimbra is not None else 'Не подтверждена' if mail_id else 'Отсутствует',
            note='; '.join(filter(None,[card.ad_error,card.zimbra_error])))

    @staticmethod
    def identity(snapshot):
        return frozenset((system,normalized(snapshot[key]).strip('{}')) for system,key in [('ad','ad_guid'),('zimbra','zimbra_id')] if snapshot.get(key))

    def _analyze_item(self,item):
        item.status='checking';self.db.commit()
        if item.record_id is not None:
            candidates=[next((c for c in json.loads(item.candidates_json) if c['id']==item.record_id),{'id':item.record_id})]
        else:
            candidates=self.blocking.search(item.input_text,limit=200,seed_created=False)
            exact=[c for c in candidates if normalized(item.input_text) in
                {normalized(c.get('login')),normalized(c.get('email')),normalized(c.get('fio'))}]
            if exact:candidates=exact
        item.candidates_json=dump(candidates)
        if not candidates:
            item.status='not_found';item.error='В справочнике нет совпадений. Проверьте ввод и время обновления справочника';return
        if len(candidates)>12:
            item.status='ambiguous';item.error='Слишком много совпадений. Выберите точную запись или уточните строку';return
        checked=[];errors=[]
        for candidate in candidates:
            try:checked.append(self.snapshot(candidate['id']))
            except Exception as exc:
                self.db.rollback();errors.append(str(exc))
        item.candidates_json=dump(candidates)
        if errors:
            # Never silently discard an unavailable candidate to make a name unique.
            item.status='error' if len(candidates)==1 else 'ambiguous';item.error='; '.join(dict.fromkeys(errors))[:2000];return
        union=frozenset().union(*(self.identity(s) for s in checked))
        full=[s for s in checked if self.identity(s)==union]
        names={normalized(s['fio']) for s in checked}
        if len(checked)>1 and (not full or len(names)>1):
            item.status='ambiguous';item.error='Найдены разные учётки или владельцы. Выберите запись явно';return
        snap=full[0] if full else checked[0]
        item.record_id=snap['record_id'];item.snapshot_json=dump(snap);item.status='ready';item.error=''
        for other in self.items(item.list_id):
            if other.id!=item.id and other.status=='ready' and self.identity(json.loads(other.snapshot_json))==self.identity(snap):
                item.status='duplicate';item.duplicate_line=other.line_number;break

    def analyze_due(self,limit=10):
        if not self._analysis_lock.acquire(blocking=False):return 0
        try:
            items=list(self.db.scalars(select(BlockingListItem).join(BlockingList,BlockingList.id==BlockingListItem.list_id).where(
                BlockingList.status=='analyzing',BlockingListItem.status.in_(['pending','checking'])).order_by(
                BlockingList.created_at,BlockingListItem.line_number).limit(limit)))
            if items:BlockingDirectoryService(self.settings,self.db).seed_created()
            for item in items:
                try:self._analyze_item(item)
                except Exception as exc:
                    self.db.rollback();item.status='error';item.error=str(exc)[:2000]
                self.db.commit()
            for row in self.db.scalars(select(BlockingList).where(BlockingList.status=='analyzing')):
                if not any(i.status in {'pending','checking'} for i in self.items(row.id)):
                    row.status='ready';row.checked_at=utcnow();row.updated_at=utcnow();row.revision+=1
            self.db.commit();return len(items)
        finally:self._analysis_lock.release()

    def choose(self,row,choices,revision):
        if row.status!='ready' or row.revision!=revision:raise ValueError('Список изменился. Обновите страницу')
        items={i.id:i for i in self.items(row.id)}
        planned=[]
        for raw in choices:
            if not raw:continue
            item_id,record_id=map(int,raw.split(':'))
            item=items.get(item_id)
            if item is None or item.status not in {'ambiguous','error','not_found'}:
                raise ValueError('Строка для уточнения не найдена')
            if record_id not in {c['id'] for c in json.loads(item.candidates_json)}:
                raise ValueError('Выберите запись из результатов этой строки')
            planned.append((item,record_id))
        if not planned:raise ValueError('Выберите хотя бы одно сопоставление')
        self._begin_reanalysis(row,revision)
        for item,record_id in planned:
            item.record_id=record_id;item.status='pending';item.error=''
        self.db.commit()

    def _begin_reanalysis(self,row,revision):
        accepted=self.db.execute(update(BlockingList).where(BlockingList.id==row.id,BlockingList.status=='ready',
            BlockingList.revision==revision).values(status='analyzing',revision=revision+1,updated_at=utcnow()))
        if accepted.rowcount!=1:raise ValueError('Список уже изменён другим запросом. Обновите страницу')

    def recheck(self,row,revision):
        if row.status!='ready' or row.revision!=revision:raise ValueError('Список изменился. Обновите страницу')
        self._begin_reanalysis(row,revision)
        for item in self.items(row.id):
            item.status='pending';item.error='';item.snapshot_json='{}';item.duplicate_line=None;item.record_id=None
        self.db.commit()

    def enqueue(self,row,selected_ids,revision,actor):
        if row.status=='queued':return row
        if row.status!='ready' or row.revision!=revision:raise ValueError('Проверка ещё выполняется или список изменился')
        checked=row.checked_at
        if checked is None or utcnow()-checked.replace(tzinfo=utcnow().tzinfo)>timedelta(hours=1):
            raise ValueError('Проверка старше часа. Нажмите «Проверить список заново»')
        items=self.items(row.id);selected=set(selected_ids)
        if not selected or not selected.issubset({i.id for i in items if i.status=='ready'}):
            raise ValueError('Выберите готовые записи из этого списка')
        plans=[]
        for item in items:
            if item.id in selected:
                snap=json.loads(item.snapshot_json)
                try:reference=self.reference(item.record_id)
                except LookupError:raise ValueError(f'Строка {item.line_number}: запись удалена; нужна повторная проверка') from None
                if reference!=snap['reference']:
                    raise ValueError(f'Строка {item.line_number}: сопоставление изменилось; нужна повторная проверка')
                if snap['dry_run']!=self.settings.dry_run:
                    raise ValueError('Режим DRY RUN изменился после проверки. Проверьте список заново')
                plans.append((item,snap))
        accepted=self.db.execute(update(BlockingList).where(BlockingList.id==row.id,BlockingList.status=='ready',
            BlockingList.revision==revision).values(status='queued',revision=revision+1,updated_at=utcnow()))
        if accepted.rowcount!=1:raise ValueError('Список уже изменён другим запросом. Обновите страницу')
        seen={}
        for item,snap in plans:
            identity=self.identity(snap)
            if identity in seen:
                item.status='duplicate';item.duplicate_line=seen[identity];continue
            operation=BlockingOperation(worker_key=snap['worker_key'],source_id=snap['source_id'],source_record_id=item.record_id,
                operator_username=actor,full_name=snap['fio'],login=snap['ad_login'],corporate_email=snap['email'],
                status=OperationStatus.RUNNING,dry_run=self.settings.dry_run)
            self.db.add(operation);self.db.flush()
            for system,key,guid,state in [('ad','ad_login','ad_guid','disabled'),('zimbra','email','zimbra_id','closed')]:
                self.db.add(BlockingQueueItem(operation_id=operation.id,system=system,target_identifier=snap[key],
                    stable_id=snap[guid],desired_state=state,status='pending',next_attempt_at=utcnow()))
            item.operation_id=operation.id;item.status='queued';seen[identity]=item.line_number
            self.db.add(AuditLog(actor=actor,action='block_accounts_requested',target=f'blocking-list:{row.id}:{item.line_number}',
                result='accepted',details=dump({'operation_id':operation.id,'record_id':item.record_id,
                    'ad_guid':snap['ad_guid'],'zimbra_id':snap['zimbra_id'],'dry_run':self.settings.dry_run})))
        self.db.add(AuditLog(actor=actor,action='blocking_list_queued',target=row.id,result='accepted',
            details=dump({'selected_lines':[i.line_number for i,_ in plans]})))
        self.db.commit();return row

class BlockingListWorker:
    def __init__(self,settings,session_factory):
        self.settings,self.session_factory=settings,session_factory
        self._stop=threading.Event();self._thread=None
    def start(self):
        if self._thread and self._thread.is_alive():return
        self._stop.clear();self._thread=threading.Thread(target=self._run,name='blocking-list-analysis',daemon=True);self._thread.start()
    def stop(self):
        self._stop.set()
        if self._thread:self._thread.join(timeout=2)
    def _run(self):
        while not self._stop.is_set():
            try:
                with self.session_factory() as db:BlockingListService(self.settings,db).analyze_due()
            except Exception:logger.exception('Ошибка проверки списка блокировки')
            if self._stop.wait(2):break
