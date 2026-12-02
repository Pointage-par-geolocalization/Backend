from datetime import datetime, date, time, timedelta, timezone
from zoneinfo import ZoneInfo
from math import radians,sin,cos,asin,sqrt
from uuid import UUID
from fastapi import Body, APIRouter, Depends, Query, File, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select, func, and_, or_
from sqlalchemy.orm import Session, selectinload
from .core import get_db, current_user, admin, employee, fail, employee_payload, iso, audit, hash_password, settings, tenant_singleton
from .models import User, Employee, Workplace, EmployeeWorkplace, Attendance, AttendanceStatus, PunchSource, SalaryRecord, Payment, AppSettings, Role, Timesheet, Site, utcnow
router=APIRouter(tags=["application"])
TZ=ZoneInfo(settings.timezone_name)

def auto_close_attendance_tick(db: Session, now: datetime | None = None) -> bool:
    """Clôture les pointages restés ouverts à 17 h, heure locale, du lundi au vendredi.

    La clôture utilise l'heure planifiée (pas l'heure tardive de reprise du serveur),
    ce qui évite de rémunérer par erreur la soirée ou le week-end après un oubli.
    """
    from .store import lock_domain, remove, emit_after_commit

    current = (now or utcnow()).astimezone(timezone.utc)
    lock_domain(db, "attendance-auto-close", "weekday-17")
    opened = db.scalars(
        select(Attendance).where(Attendance.status == AttendanceStatus.EN_COURS).with_for_update()
    ).all()
    changed = False
    for attendance in opened:
        local_entry = attendance.entry_time.astimezone(TZ)
        # Une session n'est jamais clôturée avant son propre jour ouvré à 17 h.
        cutoff_local = datetime.combine(local_entry.date(), time(17, 0), tzinfo=TZ)
        if local_entry.weekday() >= 5 or local_entry >= cutoff_local:
            continue
        cutoff_utc = cutoff_local.astimezone(timezone.utc)
        if current < cutoff_utc:
            continue
        minutes = worked_minutes_between(attendance.entry_time, cutoff_utc)
        workday = local_entry.date()
        amount = calculate_daily_salary(db, attendance.employee_code, workday, minutes)
        attendance.exit_time = cutoff_utc
        attendance.status = AttendanceStatus.TERMINEE
        attendance.worked_minutes = minutes
        attendance.daily_salary = amount
        # Le modèle ne possède pas encore de source AUTO dédiée; EMPLOYEE conserve
        # la compatibilité de l'énumération actuelle. La session est clôturée serveur.
        attendance.exit_source = PunchSource.EMPLOYEE
        cumulative = int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount), 0)).where(
            SalaryRecord.employee_code == attendance.employee_code
        )) or 0)
        db.add(SalaryRecord(
            attendance_id=attendance.id,
            employee_code=attendance.employee_code,
            date=workday,
            minutes=minutes,
            amount=amount,
            cumulative_salary=cumulative + amount,
        ))
        remove(db, "attendance_tracking", str(attendance.id))
        changed = True
    if changed:
        emit_after_commit(db, {"type": "attendance.updated"})
    return changed
class EmployeeCreate(BaseModel):
    employeeCode:str|None=None; firstName:str; lastName:str; email:str|None=None; phone:str|None=None; position:str|None=""; hireDate:date|None=None; address:str|None=None; baseDailySalary:int=Field(default=0,ge=0); contractType:str="JOURNALIER"; monthlySalary:int|None=Field(default=None,gt=0); departmentIds:list[str]=Field(min_length=1); password:str=Field(min_length=6)
    @field_validator("contractType")
    @classmethod
    def valid_contract(cls,v):
        if v not in {"JOURNALIER","CDI"}: raise ValueError("contractType doit être JOURNALIER ou CDI")
        return v
class EmployeePatch(BaseModel): firstName:str|None=None; lastName:str|None=None; email:str|None=None; phone:str|None=None; position:str|None=None; hireDate:date|None=None; address:str|None=None; baseDailySalary:int|None=Field(default=None,ge=0); contractType:str|None=None; monthlySalary:int|None=Field(default=None,gt=0); departmentIds:list[str]|None=None
class ActiveIn(BaseModel): active:bool
class PasswordUpdate(BaseModel): newPassword:str=Field(min_length=6)
class WorkplaceIn(BaseModel): name:str; latitude:float=Field(ge=-90,le=90); longitude:float=Field(ge=-180,le=180); radiusMeters:int=Field(default=100,ge=1,le=100000); geofencingEnabled:bool=True
class WorkplacePatch(BaseModel): name:str|None=None; latitude:float|None=Field(default=None,ge=-90,le=90); longitude:float|None=Field(default=None,ge=-180,le=180); radiusMeters:int|None=Field(default=None,ge=1,le=100000); geofencingEnabled:bool|None=None
class Location(BaseModel): latitude:float=Field(ge=-90,le=90); longitude:float=Field(ge=-180,le=180); altitude:float|None=None; accuracy:float=Field(default=0,ge=0); address:str|None=None
class ClockIn(BaseModel): workplaceId:UUID; location:Location
class ClockOut(BaseModel): location:Location
class AdminClockIn(BaseModel): employeeCode:str=Field(min_length=1,max_length=30); workplaceId:UUID
class AdminClockOut(BaseModel): exitTime:datetime|None=None
class PaymentIn(BaseModel):
    employeeCode:str
    amount:int=Field(gt=0)
    note:str|None=None
    type:str=Field(default="SALAIRE",min_length=1,max_length=50)
    status:str=Field(default="PAYE")
    siteId:UUID|None=None
    @field_validator("status")
    @classmethod
    def valid_payment_status(cls,v):
        if v not in {"PAYE","EN_ATTENTE","ANNULE"}: raise ValueError("Statut de paiement invalide")
        return v
class PaymentPatch(BaseModel):
    amount:int|None=Field(default=None,gt=0)
    note:str|None=None
    type:str|None=Field(default=None,min_length=1,max_length=50)
    status:str|None=None
    siteId:UUID|None=None
    @field_validator("status")
    @classmethod
    def valid_patch_payment_status(cls,v):
        if v is not None and v not in {"PAYE","EN_ATTENTE","ANNULE"}: raise ValueError("Statut de paiement invalide")
        return v
class SettingsIn(BaseModel): dailySalary:int|None=Field(default=None,ge=0); normalWorkMinutes:int|None=Field(default=None,gt=0,le=1440); toleranceMinutes:int|None=Field(default=None,ge=0); normalEntryTime:str|None=None; presenceCheckEnabled:bool|None=None; presenceCheckIntervalMinutes:int|None=Field(default=None,ge=15,le=720); companyName:str|None=None; companyAddress:str|None=None; companyPhone:str|None=None; companyEmail:str|None=None; companyNif:str|None=None; companyStat:str|None=None; defaultTaxRate:float|None=Field(default=None,ge=0,le=100); documentFooter:str|None=None

def workplace_out(w): return {"id":str(w.id),"name":w.name,"latitude":float(w.latitude),"longitude":float(w.longitude),"radiusMeters":w.radius_meters,"geofencingEnabled":w.geofencing_enabled}
def haversine(lat1,lon1,lat2,lon2):
    r=6371000; a=radians(lat2-lat1); b=radians(lon2-lon1); h=sin(a/2)**2+cos(radians(lat1))*cos(radians(lat2))*sin(b/2)**2
    return 2*r*asin(sqrt(h))
def day_bounds(now=None):
    here=(now or utcnow()).astimezone(TZ); start=datetime.combine(here.date(),time.min,TZ).astimezone(timezone.utc); return here.date(),start,start+timedelta(days=1)
def worked_minutes_between(start: datetime, end: datetime) -> int:
    """Minutes écoulées moins le chevauchement avec la pause fixe 12:00–13:00 locale."""
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    if end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    start_utc, end_utc = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    elapsed = max(0, (end_utc - start_utc).total_seconds())
    cursor = start_utc.astimezone(TZ).date()
    last_day = end_utc.astimezone(TZ).date()
    lunch_seconds = 0
    while cursor <= last_day:
        if cursor.weekday() < 5:
            lunch_start = datetime.combine(cursor, time(12, 0), tzinfo=TZ).astimezone(timezone.utc)
            lunch_end = datetime.combine(cursor, time(13, 0), tzinfo=TZ).astimezone(timezone.utc)
            lunch_seconds += max(0, (min(end_utc, lunch_end) - max(start_utc, lunch_start)).total_seconds())
        cursor += timedelta(days=1)
    return max(0, round((elapsed - lunch_seconds) / 60))

def clamp_employee_exit_to_schedule(start: datetime, end: datetime) -> datetime:
    """Pour une sortie tardive, ne jamais compter après 17 h le jour ouvré de l'entrée."""
    local_start = start.astimezone(TZ)
    local_end = end.astimezone(TZ)
    cutoff = datetime.combine(local_start.date(), time(17, 0), tzinfo=TZ)
    if local_start.weekday() < 5 and local_start < cutoff and local_end >= cutoff:
        return cutoff.astimezone(timezone.utc)
    return end
def gps(w,loc):
    distance=round(haversine(float(w.latitude),float(w.longitude),loc.latitude,loc.longitude),1); within=distance<=w.radius_meters
    return {"employeeLatitude":loc.latitude,"employeeLongitude":loc.longitude,"departmentLatitude":float(w.latitude),"departmentLongitude":float(w.longitude),"withinRadius":within,"distance":distance,"radiusMeters":w.radius_meters}
def att_out(a,db,with_names=False):
    emp=db.get(Employee,a.employee_code); w=db.get(Workplace,a.workplace_id) if a.workplace_id else None
    from .store import rows
    site=next((x for x in rows(db,"sites") if x.get("id")==str(a.site_id)),None) if a.site_id else None
    result={"id":str(a.id),"employeeCode":a.employee_code,"workDate":a.entry_time.astimezone(TZ).date().isoformat(),"workplaceId":str(a.workplace_id) if a.workplace_id else None,"departmentName":a.department_name,"siteId":str(a.site_id) if a.site_id else None,"status":a.status.value,"entryTime":iso(a.entry_time),"exitTime":iso(a.exit_time),"workedMinutes":a.worked_minutes,"dailySalary":a.daily_salary,"entrySource":a.entry_source.value,"exitSource":a.exit_source.value if a.exit_source else None,"entryLocation":a.entry_location,"exitLocation":a.exit_location,"entryGpsCheck":a.entry_gps_check,"exitGpsCheck":a.exit_gps_check,"employeePhotoUrl":emp.photo_url if emp else None}
    if with_names:
        result.update(employeeName=f"{emp.first_name} {emp.last_name}" if emp else "",siteName=site.get("name") if site else None)
        cfg=tenant_singleton(db,AppSettings,1)
        tolerance=int(cfg.tolerance_minutes if cfg else 10)
        entry_time=(cfg.normal_entry_time if cfg else "08:00")
        try:
            hh,mm=map(int,entry_time.split(":")); scheduled=datetime.combine(a.entry_time.astimezone(TZ).date(),time(hh,mm),tzinfo=TZ)
            result["isLate"]=(a.entry_time.astimezone(TZ)>scheduled+timedelta(minutes=tolerance))
        except (ValueError,AttributeError): result["isLate"]=False
    return result
def balance(db,code):
    earned=db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==code)) or 0
    paid=db.scalar(select(func.coalesce(func.sum(Payment.amount),0)).where(Payment.employee_code==code,Payment.deleted_at.is_(None),Payment.status=="PAYE")) or 0
    return {"earned":int(earned),"paid":int(paid),"due":int(earned-paid)}
def ensure_employee_access(user,code):
    if user.role==Role.employee and user.employee_code!=code: fail(403,"FORBIDDEN","Accès réservé à vos données.")

def parse_uuid(value,label="identifiant"):
    try:return UUID(str(value))
    except (ValueError,TypeError,AttributeError):fail(400,"VALIDATION_ERROR",f"Le {label} est invalide.")

def check_workplace(db,code,wid):
    try: parsed=UUID(str(wid))
    except (ValueError,TypeError,AttributeError): fail(400,"VALIDATION_ERROR","Identifiant du lieu invalide.")
    w=db.get(Workplace,parsed)
    if not w: fail(404,"NOT_FOUND","Lieu de travail introuvable.")
    if not db.get(Employee,code) or not any(str(x.id)==str(w.id) for x in db.get(Employee,code).workplaces): fail(422,"DEPARTMENT_NOT_ALLOWED","Vous n'êtes pas autorisé à pointer sur ce lieu.")
    return w

def calculate_daily_salary(db,code,work_date,minutes):
    e=db.get(Employee,code); st=work_date
    prev=db.scalars(select(SalaryRecord.minutes).where(SalaryRecord.employee_code==code,SalaryRecord.date==st)).all(); all_minutes=sum(prev)+minutes
    cfg=tenant_singleton(db,AppSettings,1); normal=cfg.normal_work_minutes if cfg else 480
    from math import floor
    total=floor(e.base_daily_salary*min(all_minutes,normal)/normal+0.5) if normal else 0
    previously=sum(db.scalars(select(SalaryRecord.amount).where(SalaryRecord.employee_code==code,SalaryRecord.date==st)).all())
    return max(0,total-previously)

@router.get('/employees')
def employees(active:bool|None=None,q:str|None=None,departmentId:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
    stmt=select(Employee).options(selectinload(Employee.workplaces)).order_by(Employee.last_name,Employee.first_name)
    if active is not None: stmt=stmt.where(Employee.active==active)
    if q: stmt=stmt.where((Employee.first_name.ilike(f"%{q}%"))|(Employee.last_name.ilike(f"%{q}%"))|(Employee.employee_code.ilike(f"%{q}%")))
    if departmentId: stmt=stmt.join(Employee.workplaces).where(Workplace.id==parse_uuid(departmentId,"lieu de travail"))
    return [employee_payload(e,db) for e in db.scalars(stmt).unique()]
@router.get('/employees/{code}')
def get_employee(code:str,user:User=Depends(current_user),db:Session=Depends(get_db)):
    ensure_employee_access(user,code); e=db.scalar(select(Employee).options(selectinload(Employee.workplaces)).where(Employee.employee_code==code))
    if not e: fail(404,"NOT_FOUND","Salarié introuvable.")
    return employee_payload(e,db)
@router.get('/me/employee')
def my_employee(user:User=Depends(employee),db:Session=Depends(get_db)): return get_employee(user.employee_code,user,db)
@router.post('/employees',status_code=201)
def create_employee(data:EmployeeCreate,user:User=Depends(admin),db:Session=Depends(get_db)):
    seq=db.execute(__import__("sqlalchemy").text("SELECT nextval('employee_number_seq')")).scalar_one()
    employee_number=f"ID-{seq:03d}"
    # Nouveau formulaire: aucun code public n'est demandé. Les clients antérieurs
    # peuvent encore transmettre un code de connexion existant sans le réécrire.
    code=(data.employeeCode or "").strip() or employee_number
    if len(code)>30: fail(400,"VALIDATION_ERROR","Le code de connexion est limité à 30 caractères.")
    if not data.firstName.strip() or not data.lastName.strip(): fail(400,"VALIDATION_ERROR","Le prénom et le nom sont obligatoires.")
    if db.scalar(select(Employee.employee_code).where(func.lower(Employee.employee_code)==code.lower())): fail(409,"EMPLOYEE_CODE_TAKEN","Cet identifiant est déjà utilisé par un autre salarié.")
    ws=[]
    for wid in data.departmentIds:
        w=db.get(Workplace,parse_uuid(wid,"lieu de travail"))
        if not w: fail(400,"VALIDATION_ERROR","Un lieu de travail est invalide.")
        ws.append(w)
    email=data.email.strip().lower() if data.email and data.email.strip() else None
    if email and db.scalar(select(User.id).where(func.lower(User.email)==email)): fail(409,"EMAIL_TAKEN","Cette adresse e-mail est déjà utilisée.")
    if data.contractType=="CDI" and not data.monthlySalary: fail(400,"VALIDATION_ERROR","Le salaire mensuel est obligatoire pour un contrat CDI.")
    e=Employee(employee_code=code,employee_number=employee_number,first_name=data.firstName.strip(),last_name=data.lastName.strip(),email=email,phone=data.phone,position=data.position or "",hire_date=data.hireDate,address=data.address,base_daily_salary=data.baseDailySalary,contract_type=data.contractType,monthly_salary=data.monthlySalary,workplaces=ws)
    db.add(e); db.flush(); db.add(User(role=Role.employee,employee_code=code,email=email,password_hash=hash_password(data.password))); audit(db,user,"EMPLOYEE_CREATED",code,f"Salarié {e.first_name} {e.last_name} ({code}) créé"); db.commit(); return employee_payload(e,db)
@router.patch('/employees/{code}')
def patch_employee(code:str,data:EmployeePatch,user:User=Depends(admin),db:Session=Depends(get_db)):
    from .store import lock_domain
    lock_domain(db,"employees",code)
    e=db.get(Employee,code)
    if not e: fail(404,"NOT_FOUND","Salarié introuvable.")
    account=db.scalar(select(User).where(User.employee_code==code))
    fields=data.model_fields_set
    for field,key in [("firstName","first_name"),("lastName","last_name"),("email","email"),("phone","phone"),("position","position"),("hireDate","hire_date"),("address","address"),("baseDailySalary","base_daily_salary"),("contractType","contract_type"),("monthlySalary","monthly_salary")]:
        if field in fields:
            v=getattr(data,field)
            if field in ("firstName","lastName") and (v is None or not v.strip()): fail(400,"VALIDATION_ERROR","Le prénom et le nom ne peuvent pas être vides.")
            if field=="baseDailySalary" and v is None: fail(400,"VALIDATION_ERROR","Le salaire journalier ne peut pas être nul.")
            if field=="email":
                email=v.strip().lower() if v and v.strip() else None
                if email and db.scalar(select(User.id).where(func.lower(User.email)==email,User.id!=account.id if account else True)): fail(409,"EMAIL_TAKEN","Cette adresse e-mail est déjà utilisée.")
                e.email=email
                if account: account.email=email
            else: setattr(e,key,v.strip() if field in ("firstName","lastName") else (v or "" if field=="position" else v))
    if "contractType" in fields and data.contractType not in {"JOURNALIER","CDI"}: fail(400,"VALIDATION_ERROR","Le type de contrat doit être JOURNALIER ou CDI.")
    if e.contract_type=="CDI" and not e.monthly_salary: fail(400,"VALIDATION_ERROR","Le salaire mensuel est obligatoire pour un contrat CDI.")
    if "departmentIds" in fields:
        if data.departmentIds is None: fail(400,"VALIDATION_ERROR","Au moins un lieu de travail est requis.")
        if not data.departmentIds: fail(400,"VALIDATION_ERROR","Au moins un lieu de travail est requis.")
        selected=[db.get(Workplace,parse_uuid(i,"lieu de travail")) for i in data.departmentIds]
        if any(w is None for w in selected): fail(400,"VALIDATION_ERROR","Un lieu de travail est invalide.")
        e.workplaces=selected
    audit(db,user,"EMPLOYEE_UPDATED",code,"Fiche salarié modifiée");db.commit();return employee_payload(e,db)
@router.patch('/employees/{code}/active',status_code=204)
def active_employee(code:str,data:ActiveIn,user:User=Depends(admin),db:Session=Depends(get_db)):
    from .store import lock_domain
    lock_domain(db,"employees",code)
    e=db.get(Employee,code); u=db.scalar(select(User).where(User.employee_code==code))
    if not e or not u:fail(404,"NOT_FOUND","Salarié introuvable.")
    e.active=data.active;u.active=data.active;u.token_version+=1
    if not data.active: db.execute(__import__('sqlalchemy').update(__import__('app.models',fromlist=['RefreshToken']).RefreshToken).where(__import__('app.models',fromlist=['RefreshToken']).RefreshToken.user_id==u.id).values(revoked_at=utcnow()))
    audit(db,user,"EMPLOYEE_ENABLED" if data.active else "EMPLOYEE_DISABLED",code,"Statut du salarié modifié");uid=str(u.id);db.commit()
    if not data.active:
        from .store import emit_after_commit
        emit_after_commit(db,{"type":"session.revoked"},{uid})
@router.put('/employees/{code}/password',status_code=204)
def employee_password(code:str,data:PasswordUpdate,user:User=Depends(admin),db:Session=Depends(get_db)):
    from .store import lock_domain
    lock_domain(db,"employees",code)
    u=db.scalar(select(User).where(User.employee_code==code))
    if not u:fail(404,"NOT_FOUND","Salarié introuvable.")
    u.password_hash=hash_password(data.newPassword);u.token_version+=1
    from .models import RefreshToken
    db.execute(__import__('sqlalchemy').update(RefreshToken).where(RefreshToken.user_id==u.id).values(revoked_at=utcnow()))
    audit(db,user,"EMPLOYEE_PASSWORD_CHANGED",code,"Mot de passe de salarié modifié");uid=str(u.id);db.commit()
    from .store import emit_after_commit
    emit_after_commit(db,{"type":"session.revoked"},{uid})
@router.delete('/employees/{code}',status_code=204)
def delete_employee(code:str,user:User=Depends(admin),db:Session=Depends(get_db)):
    from .store import lock_domain
    lock_domain(db,"employees",code)
    e=db.get(Employee,code)
    if not e:fail(404,"NOT_FOUND","Salarié introuvable.")
    if db.scalar(select(Attendance.id).where(Attendance.employee_code==code).limit(1)) or db.scalar(select(Payment.id).where(Payment.employee_code==code).limit(1)):fail(409,"HAS_HISTORY","Ce salarié possède un historique. Désactivez-le plutôt.")
    u=db.scalar(select(User).where(User.employee_code==code))
    if u:
        from .store import rows,save,remove
        uid=str(u.id)
        for chat in rows(db,"chats"):
            if chat.get("directUserId")==uid:
                chat_id=str(chat.get("id"))
                for m in rows(db,"messages"):
                    if m.get("chatId")==chat_id: remove(db,"messages",str(m.get("id")))
                for r in rows(db,"reads"):
                    if r.get("chatId")==chat_id: remove(db,"reads",f"{chat_id}:{r.get('userId')}")
                remove(db,"chats",chat_id)
            elif uid in chat.get("memberIds",[]):
                chat["memberIds"]=[x for x in chat.get("memberIds",[]) if x!=uid];save(db,"chats",chat,str(chat["id"]))
        for domain in ("site_members","leaves","attendance_tracking"):
            for item in rows(db,domain):
                if item.get("employeeCode")==code or (domain=="attendance_tracking" and item.get("employeeCode")==code):remove(db,domain,str(item.get("id") or item.get("attendanceId")))
    else: uid=None
    audit(db,user,"EMPLOYEE_DELETED",code,f"Salarié {e.first_name} {e.last_name} ({code}) supprimé");db.delete(e);db.commit()
    if uid:
        from .store import emit_after_commit
        emit_after_commit(db,{"type":"session.revoked"},{uid})
@router.get('/employees/{code}/balance')
def employee_balance(code:str,user:User=Depends(current_user),db:Session=Depends(get_db)):ensure_employee_access(user,code);return balance(db,code)
@router.get('/me/balance')
def my_balance(user:User=Depends(employee),db:Session=Depends(get_db)):return balance(db,user.employee_code)

@router.put("/employees/{code}/photo")
async def update_employee_photo(code: str, file: UploadFile = File(...), user: User = Depends(admin), db: Session = Depends(get_db)):
    e = db.get(Employee, code)
    if not e: fail(404, "NOT_FOUND", "Salarié introuvable.")
    if file.content_type not in {"image/jpeg", "image/png", "image/webp"}: fail(400, "VALIDATION_ERROR", "La photo doit être au format JPEG, PNG ou WebP.")
    data = await file.read()
    if not data or len(data) > 2 * 1024 * 1024: fail(400, "VALIDATION_ERROR", "La photo est obligatoire et ne doit pas dépasser 2 Mo.")
    import base64
    e.photo_url = f"data:{file.content_type};base64," + base64.b64encode(data).decode("ascii")
    audit(db, user, "EMPLOYEE_PHOTO_UPDATED", code, "Photo du salarié mise à jour")
    db.commit(); db.refresh(e)
    return employee_payload(e, db)

@router.get('/workplaces')
def workplaces(user:User=Depends(current_user),db:Session=Depends(get_db)):
    stmt=select(Workplace).order_by(Workplace.name)
    if user.role==Role.employee:
        employee_row=db.get(Employee,user.employee_code)
        if not employee_row:return []
        return [workplace_out(w) for w in employee_row.workplaces]
    return [workplace_out(w) for w in db.scalars(stmt)]
@router.post('/workplaces',status_code=201)
def create_workplace(data:WorkplaceIn,user:User=Depends(admin),db:Session=Depends(get_db)):
    w=Workplace(name=data.name,latitude=data.latitude,longitude=data.longitude,radius_meters=data.radiusMeters,geofencing_enabled=data.geofencingEnabled);db.add(w);db.flush();audit(db,user,"WORKPLACE_CREATED",w.id,w.name);db.commit();return workplace_out(w)
@router.patch('/workplaces/{wid}')
def update_workplace(wid:str,data:WorkplacePatch,user:User=Depends(admin),db:Session=Depends(get_db)):
    from .store import lock_domain
    lock_domain(db,"workplaces",wid)
    w=db.get(Workplace,parse_uuid(wid,"lieu de travail"));
    if not w:fail(404,"NOT_FOUND","Lieu de travail introuvable.")
    for src,dst in [("name","name"),("latitude","latitude"),("longitude","longitude"),("radiusMeters","radius_meters"),("geofencingEnabled","geofencing_enabled")]:
        if src in data.model_fields_set:
            value=getattr(data,src)
            if value is None: fail(400,"VALIDATION_ERROR",f"Le champ {src} ne peut pas être nul.")
            if src=="name" and not value.strip(): fail(400,"VALIDATION_ERROR","Le nom du lieu est obligatoire.")
            setattr(w,dst,value.strip() if src=="name" else value)
    audit(db,user,"WORKPLACE_UPDATED",w.id,w.name);db.commit();return workplace_out(w)
@router.delete('/workplaces/{wid}',status_code=204)
def delete_workplace(wid:str,user:User=Depends(admin),db:Session=Depends(get_db)):
    from .store import lock_domain,rows,save
    lock_domain(db,"workplaces",wid)
    w=db.get(Workplace,parse_uuid(wid,"lieu de travail"));
    if not w:fail(404,"NOT_FOUND","Lieu de travail introuvable.")
    for site in rows(db,"sites"):
        if site.get("workplaceId")==str(w.id): site["workplaceId"]=None;save(db,"sites",site,str(site["id"]))
    audit(db,user,"WORKPLACE_DELETED",w.id,w.name);db.delete(w);db.commit()
@router.get('/settings')
def get_settings(user:User=Depends(current_user),db:Session=Depends(get_db)):
    s=tenant_singleton(db,AppSettings,1)
    if not s:return {"dailySalary":20000,"normalWorkMinutes":480,"toleranceMinutes":10,"normalEntryTime":"08:00","presenceCheckEnabled":True,"presenceCheckIntervalMinutes":60,"companyName":"","companyAddress":"","companyPhone":"","companyEmail":"","companyNif":"","companyStat":"","defaultTaxRate":0,"documentFooter":""}
    return settings_out(s)
def settings_out(s):return {"dailySalary":s.daily_salary,"normalWorkMinutes":s.normal_work_minutes,"toleranceMinutes":s.tolerance_minutes,"normalEntryTime":s.normal_entry_time,"presenceCheckEnabled":s.presence_check_enabled,"presenceCheckIntervalMinutes":s.presence_check_interval_minutes,"companyName":s.company_name or "","companyAddress":s.company_address or "","companyPhone":s.company_phone or "","companyEmail":s.company_email or "","companyNif":s.company_nif or "","companyStat":s.company_stat or "","defaultTaxRate":float(s.default_tax_rate or 0),"documentFooter":s.document_footer or ""}
@router.put('/settings')
def put_settings(data:SettingsIn,user:User=Depends(admin),db:Session=Depends(get_db)):
    s=tenant_singleton(db,AppSettings,1) or AppSettings(id=1);db.add(s)
    for a,b in [("dailySalary","daily_salary"),("normalWorkMinutes","normal_work_minutes"),("toleranceMinutes","tolerance_minutes"),("normalEntryTime","normal_entry_time"),("presenceCheckEnabled","presence_check_enabled"),("presenceCheckIntervalMinutes","presence_check_interval_minutes"),("companyName","company_name"),("companyAddress","company_address"),("companyPhone","company_phone"),("companyEmail","company_email"),("companyNif","company_nif"),("companyStat","company_stat"),("defaultTaxRate","default_tax_rate"),("documentFooter","document_footer")]:
        if a in data.model_fields_set:
            value=getattr(data,a)
            if value is None and not (a.startswith("company") or a=="documentFooter"):
                fail(400,"VALIDATION_ERROR",f"Le champ {a} ne peut pas être nul.")
            if a=="normalEntryTime" and value is not None:
                try: datetime.strptime(value,"%H:%M")
                except ValueError: fail(400,"VALIDATION_ERROR","Heure d'entrée invalide (HH:mm).")
            if a.startswith("company") or a=="documentFooter": value=value or ""
            setattr(s,b,value)
    audit(db,user,"SETTINGS_UPDATED",1,"Paramètres modifiés");db.commit();return settings_out(s)

@router.post('/attendance/clock-in')
def clock_in(data:ClockIn,user:User=Depends(employee),db:Session=Depends(get_db)):
    code=user.employee_code
    emp=db.get(Employee,code)
    if emp and emp.contract_type=="CDI": fail(403,"CONTRACT_USES_TIMESHEET","Le contrat CDI utilise le Timesheet hebdomadaire, pas le pointage direct.")
    from .store import lock_domain
    lock_domain(db,"attendance",code)
    if db.scalar(select(Attendance.id).where(Attendance.employee_code==code,Attendance.status==AttendanceStatus.EN_COURS)):fail(409,"ALREADY_CLOCKED_IN","Vous avez déjà un pointage en cours.")
    w=check_workplace(db,code,data.workplaceId);check=gps(w,data.location)
    if w.geofencing_enabled and not check['withinRadius']:fail(422,"GPS_OUT_OF_RANGE","Pointage refusé — vous êtes en dehors du rayon autorisé.",{"distance":check['distance'],"radiusMeters":w.radius_meters})
    at=Attendance(employee_code=code,workplace_id=w.id,department_name=w.name,status=AttendanceStatus.EN_COURS,entry_time=utcnow(),entry_source=PunchSource.EMPLOYEE,entry_location=data.location.model_dump(),entry_gps_check=check)
    from .sites_api import _effective_site_id
    site_id=_effective_site_id(db,w.id,at.entry_time,None)
    if site_id:
        try: at.site_id=UUID(site_id)
        except (ValueError,TypeError): pass
    db.add(at);db.commit();db.refresh(at)
    from .store import emit_after_commit
    emit_after_commit(db,{"type":"attendance.updated"})
    return {"attendance":att_out(at,db),"gpsCheck":check}
@router.post('/attendance/clock-out')
def clock_out(data:ClockOut,user:User=Depends(employee),db:Session=Depends(get_db)):
    from .store import lock_domain
    lock_domain(db,"attendance",user.employee_code)
    at=db.scalar(select(Attendance).where(Attendance.employee_code==user.employee_code,Attendance.status==AttendanceStatus.EN_COURS).with_for_update())
    if not at:fail(409,"NO_OPEN_SESSION","Aucun pointage en cours.")
    w=db.get(Workplace,at.workplace_id) if at.workplace_id else None; check=gps(w,data.location) if w else {"withinRadius":True,"distance":0,"radiusMeters":0,"location":data.location.model_dump()}
    now=clamp_employee_exit_to_schedule(at.entry_time,utcnow());mins=worked_minutes_between(at.entry_time,now);workday=at.entry_time.astimezone(TZ).date();amount=calculate_daily_salary(db,user.employee_code,workday,mins)
    at.exit_time=now;at.status=AttendanceStatus.TERMINEE;at.worked_minutes=mins;at.daily_salary=amount;at.exit_source=PunchSource.EMPLOYEE;at.exit_location=data.location.model_dump();at.exit_gps_check=check
    prev=int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==user.employee_code)) or 0);db.add(SalaryRecord(attendance_id=at.id,employee_code=user.employee_code,date=workday,minutes=mins,amount=amount,cumulative_salary=prev+amount))
    from .store import emit_after_commit, remove
    remove(db,"attendance_tracking",str(at.id))
    db.commit()
    emit_after_commit(db,{"type":"attendance.updated"})
    return {"workedMinutes":mins,"dailySalary":amount,"gpsCheck":check}
@router.get('/me/attendance/today')
def today_att(user:User=Depends(employee),db:Session=Depends(get_db)):
    d,start,end=day_bounds()
    rows=db.scalars(select(Attendance).where(
        Attendance.employee_code==user.employee_code,
        or_(and_(Attendance.entry_time>=start,Attendance.entry_time<end), Attendance.status==AttendanceStatus.EN_COURS)
    ).order_by(Attendance.entry_time)).all()
    return [att_out(a,db) for a in rows]
@router.get('/me/attendance')
def my_att(limit:int=Query(60,ge=1,le=300),user:User=Depends(employee),db:Session=Depends(get_db)):
    rows=db.scalars(select(Attendance).where(Attendance.employee_code==user.employee_code).order_by(Attendance.entry_time.desc()).limit(limit)).all();return [att_out(a,db) for a in rows]
def _attendance_stmt(date_:str|None,from_:str|None,to_:str|None,employeeCode:str|None,siteId:str|None,status:str|None):
    stmt=select(Attendance)
    def valid_day(v,label):
        try:return date.fromisoformat(v)
        except (ValueError,TypeError):fail(400,"VALIDATION_ERROR",f"La date {label} est invalide.")
    if date_ and (from_ or to_): fail(400,"VALIDATION_ERROR","Utilisez date ou from/to, pas les deux.")
    if date_:
        target=valid_day(date_,"date"); ds=datetime.combine(target,time.min,TZ).astimezone(timezone.utc); de=datetime.combine(target+timedelta(days=1),time.min,TZ).astimezone(timezone.utc);stmt=stmt.where(Attendance.entry_time>=ds,Attendance.entry_time<de)
    if from_:
        target=valid_day(from_,"from"); ds=datetime.combine(target,time.min,TZ).astimezone(timezone.utc);stmt=stmt.where(Attendance.entry_time>=ds)
    if to_:
        target=valid_day(to_,"to"); de=datetime.combine(target+timedelta(days=1),time.min,TZ).astimezone(timezone.utc);stmt=stmt.where(Attendance.entry_time<de)
    if from_ and to_ and valid_day(from_,"from")>valid_day(to_,"to"): fail(400,"VALIDATION_ERROR","La date from doit précéder to.")
    if employeeCode: stmt=stmt.where(Attendance.employee_code==employeeCode)
    if siteId: stmt=stmt.where(Attendance.site_id==parse_uuid(siteId,"chantier"))
    if status:
        status=status.upper()
        if status not in {x.value for x in AttendanceStatus}: fail(400,"VALIDATION_ERROR","Statut de présence invalide.")
        stmt=stmt.where(Attendance.status==AttendanceStatus(status))
    return stmt

@router.get('/attendance')
def list_att(date_:str|None=Query(None,alias='date'),from_:str|None=Query(None,alias='from'),to_:str|None=Query(None,alias='to'),employeeCode:str|None=None,siteId:str|None=None,status:str|None=None,limit:int=Query(500,ge=1,le=1000),user:User=Depends(admin),db:Session=Depends(get_db)):
    stmt=_attendance_stmt(date_,from_,to_,employeeCode,siteId,status).order_by(Attendance.entry_time.asc()).limit(limit)
    return [att_out(a,db,True) for a in db.scalars(stmt)]

@router.get('/attendance/calendar')
def attendance_calendar(employeeCode: str, month: str, user: User = Depends(admin), db: Session = Depends(get_db)):
    try:
        first = date.fromisoformat(month + "-01"); next_month = date(first.year + (first.month == 12), 1 if first.month == 12 else first.month + 1, 1)
    except ValueError: fail(400, "VALIDATION_ERROR", "Le mois doit être au format YYYY-MM.")
    if not db.get(Employee, employeeCode): fail(404, "NOT_FOUND", "Salarié introuvable.")
    start = datetime.combine(first, time.min, TZ).astimezone(timezone.utc); end = datetime.combine(next_month, time.min, TZ).astimezone(timezone.utc)
    sessions = db.scalars(select(Attendance).where(Attendance.employee_code == employeeCode, Attendance.entry_time >= start, Attendance.entry_time < end)).all(); by_day = {}
    for a in sessions:
        day=a.entry_time.astimezone(TZ).date().isoformat(); local_hour=a.entry_time.astimezone(TZ).hour; by_day.setdefault(day,{"workedMinutes":0,"sessions":0,"morning":False,"afternoon":False}); by_day[day]["workedMinutes"] += int(a.worked_minutes or 0); by_day[day]["sessions"] += 1; by_day[day]["morning"] |= local_hour < 13; by_day[day]["afternoon"] |= local_hour >= 13
    leave_by_day = {}
    for leave in __import__(".store", fromlist=["rows"]).rows(db, "leaves"):
        if leave.get("employeeCode") == employeeCode and leave.get("status") == "ACCEPTEE":
            try:
                leave_start=date.fromisoformat(str(leave.get("startDate"))); leave_end=date.fromisoformat(str(leave.get("endDate")))
                while leave_start <= leave_end:
                    if first <= leave_start < next_month: leave_by_day[leave_start.isoformat()] = leave.get("type") or "CONGE"
                    leave_start += timedelta(days=1)
            except (TypeError, ValueError):
                pass
    days=[]; cursor=first
    while cursor < next_month:
        item=by_day.get(cursor.isoformat(),{"workedMinutes":0,"sessions":0,"morning":False,"afternoon":False}); minutes=item["workedMinutes"]; status="FULL" if (minutes>=360 or (item.get("morning") and item.get("afternoon"))) else ("MORNING" if item.get("morning") else ("AFTERNOON" if item.get("afternoon") else "NONE"))
        leave_type = leave_by_day.get(cursor.isoformat())
        if leave_type: status = "LEAVE"
        days.append({"date":cursor.isoformat(),"status":status,"leaveType":leave_type,"workedMinutes":minutes,"sessions":item["sessions"]}); cursor += timedelta(days=1)
    return {"employeeCode":employeeCode,"month":month,"days":days}

@router.get('/attendance/late-stats')
def attendance_late_stats(employeeCode: str, from_: date = Query(..., alias="from"), to_: date = Query(..., alias="to"), user: User = Depends(admin), db: Session = Depends(get_db)):
    if to_ < from_: fail(400, "VALIDATION_ERROR", "La date de fin doit être postérieure à la date de début.")
    employee_row = db.get(Employee, employeeCode)
    if not employee_row: fail(404, "NOT_FOUND", "Salarié introuvable.")
    cfg=tenant_singleton(db,AppSettings,1)
    normal_entry=(cfg.normal_entry_time if cfg else "08:00") or "08:00"
    tolerance=int(cfg.tolerance_minutes if cfg else 10)
    try: hh,mm=map(int,normal_entry.split(":"))
    except (ValueError, AttributeError): hh,mm=8,0
    rows=db.scalars(select(Attendance).where(Attendance.employee_code==employeeCode, Attendance.entry_time >= datetime.combine(from_,time.min,TZ).astimezone(timezone.utc), Attendance.entry_time < datetime.combine(to_+timedelta(days=1),time.min,TZ).astimezone(timezone.utc)).order_by(Attendance.entry_time)).all()
    weeks={}
    for attendance in rows:
        local=attendance.entry_time.astimezone(TZ); scheduled=datetime.combine(local.date(),time(hh,mm),tzinfo=TZ)+timedelta(minutes=tolerance)
        key=(local.date()-timedelta(days=local.weekday())).isoformat()
        bucket=weeks.setdefault(key,{"weekStart":key,"lateMinutes":0,"attendanceDays":0,"lateDays":0})
        bucket["attendanceDays"] += 1
        if local > scheduled:
            bucket["lateDays"] += 1; bucket["lateMinutes"] += int((local-scheduled).total_seconds()//60)
    result=[]
    cursor=from_-timedelta(days=from_.weekday())
    last=to_-timedelta(days=to_.weekday())
    while cursor <= last:
        key=cursor.isoformat(); bucket=weeks.get(key,{"weekStart":key,"lateMinutes":0,"attendanceDays":0,"lateDays":0})
        denominator=max(1,int(bucket["attendanceDays"]))
        bucket["lateRate"] = round(bucket["lateDays"]*100/denominator,2)
        bucket["withinTolerance"] = bucket["lateRate"] < 5
        result.append(bucket); cursor += timedelta(days=7)
    return {"employeeCode":employeeCode,"employeeName":f"{employee_row.first_name} {employee_row.last_name}","thresholdPercent":5,"weeks":result}

@router.get('/attendance/totals')
def attendance_totals(date_:str|None=Query(None,alias='date'),from_:str|None=Query(None,alias='from'),to_:str|None=Query(None,alias='to'),employeeCode:str|None=None,siteId:str|None=None,status:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
    stmt=_attendance_stmt(date_,from_,to_,employeeCode,siteId,status)
    rows=db.scalars(stmt.order_by(Attendance.entry_time)).all(); grouped={}
    for a in rows:
        key=(a.employee_code,a.entry_time.astimezone(TZ).date().isoformat())
        if key not in grouped:
            emp=db.get(Employee,a.employee_code); grouped[key]={"employeeCode":a.employee_code,"employeeName":f"{emp.first_name} {emp.last_name}" if emp else a.employee_code,"date":key[1],"totalMinutes":0}
        grouped[key]["totalMinutes"]+=int(a.worked_minutes or 0)
    result=list(grouped.values())
    for x in result:x["totalHours"]=round(x["totalMinutes"]/60,2)
    return result
@router.post('/admin/attendance/clock-in')
def admin_clock_in(data:AdminClockIn,user:User=Depends(admin),db:Session=Depends(get_db)):
    code=data.employeeCode.strip(); emp=db.get(Employee,code)
    if not emp:fail(404,"NOT_FOUND","Salarié introuvable.")
    if emp.contract_type=="CDI": fail(403,"CONTRACT_USES_TIMESHEET","Le contrat CDI utilise le Timesheet hebdomadaire, pas le pointage direct.")
    if not emp.active:fail(422,"ACCOUNT_DISABLED","Ce salarié est désactivé.")
    from .store import lock_domain
    lock_domain(db,"attendance",code)
    w=db.get(Workplace,data.workplaceId)
    if not w:fail(404,"NOT_FOUND","Lieu de travail introuvable.")
    if db.scalar(select(Attendance.id).where(Attendance.employee_code==code,Attendance.status==AttendanceStatus.EN_COURS)):fail(409,"ALREADY_CLOCKED_IN","Ce salarié a déjà un pointage en cours.")
    a=Attendance(employee_code=code,workplace_id=w.id,department_name=w.name,entry_time=utcnow(),entry_source=PunchSource.ADMIN)
    from .store import emit_after_commit
    from .sites_api import _effective_site_id
    site_id=_effective_site_id(db,w.id,a.entry_time,None)
    if site_id:
        try:a.site_id=UUID(site_id)
        except (ValueError,TypeError):pass
    db.add(a);db.flush();audit(db,user,"ATTENDANCE_CREATED",a.id,f"Pointage démarré à distance pour {emp.first_name} {emp.last_name} ({w.name})");attendance_id=str(a.id);db.commit();emit_after_commit(db,{"type":"attendance.updated"});return {"id":attendance_id}
@router.post('/admin/attendance/{aid}/clock-out')
def admin_clock_out(aid:UUID,data:AdminClockOut,user:User=Depends(admin),db:Session=Depends(get_db)):
    a=db.get(Attendance,aid);
    if not a:fail(404,"NOT_FOUND","Pointage introuvable.")
    from .store import lock_domain
    lock_domain(db,"attendance",a.employee_code)
    a=db.scalar(select(Attendance).where(Attendance.id==aid).with_for_update())
    if a.status!=AttendanceStatus.EN_COURS:fail(409,"ALREADY_FINISHED","Ce pointage est déjà terminé.")
    exit_time=data.exitTime or utcnow()
    if exit_time.tzinfo is None: exit_time=exit_time.replace(tzinfo=TZ)
    if exit_time<a.entry_time or exit_time>utcnow():fail(400,"VALIDATION_ERROR","Heure de sortie invalide.")
    mins=worked_minutes_between(a.entry_time,exit_time);d=a.entry_time.astimezone(TZ).date();amount=calculate_daily_salary(db,a.employee_code,d,mins);a.exit_time=exit_time;a.status=AttendanceStatus.TERMINEE;a.worked_minutes=mins;a.daily_salary=amount;a.exit_source=PunchSource.ADMIN
    prev=int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==a.employee_code)) or 0);db.add(SalaryRecord(attendance_id=a.id,employee_code=a.employee_code,date=d,minutes=mins,amount=amount,cumulative_salary=prev+amount));audit(db,user,"ATTENDANCE_UPDATED",a.id,"Pointage arrêté à distance")
    from .store import emit_after_commit, remove
    remove(db,"attendance_tracking",str(a.id))
    db.commit()
    emit_after_commit(db,{"type":"attendance.updated"})
    return {"workedMinutes":mins,"dailySalary":amount}
@router.get('/me/salary')
def my_salary(user:User=Depends(employee),db:Session=Depends(get_db)):
    rows=db.scalars(select(SalaryRecord).where(SalaryRecord.employee_code==user.employee_code).order_by(SalaryRecord.created_at.desc())).all();bal=balance(db,user.employee_code);return {"records":[{"id":str(r.id),"employeeCode":r.employee_code,"attendanceId":str(r.attendance_id),"workDate":r.date.isoformat(),"workedMinutes":r.minutes,"dailySalary":r.amount,"cumulativeSalary":r.cumulative_salary,"createdAt":iso(r.created_at)} for r in rows],**bal,"totalMinutes":sum(r.minutes for r in rows)}
@router.get('/salary/summary')
def salary_summary(user:User=Depends(admin),db:Session=Depends(get_db)):
    result=[]; totals={"earned":0,"paid":0,"due":0}
    for e in db.scalars(select(Employee).order_by(Employee.last_name,Employee.first_name)):
        b=balance(db,e.employee_code);result.append({"employee":employee_payload(e,db),**b});
        for k in totals:totals[k]+=b[k]
    return {"rows":result,"totals":totals}
class TimesheetEntryIn(BaseModel):
    hours:float=Field(ge=0,le=24)
    note:str|None=Field(default=None,max_length=500)
class TimesheetSaveIn(BaseModel): entries:list[TimesheetEntryIn]=Field(min_length=7,max_length=7)
class TimesheetRejectIn(BaseModel): reason:str=Field(min_length=3,max_length=1000)
def _timesheet_out(sheet, employee_row=None):
    return {"id":str(sheet.id),"employeeCode":sheet.employee_code,"employeeName":f"{employee_row.first_name} {employee_row.last_name}" if employee_row else None,"weekStart":sheet.week_start.isoformat(),"entries":sheet.entries,"status":sheet.status,"submittedAt":iso(sheet.submitted_at),"approvedAt":iso(sheet.approved_at),"approvedBy":str(sheet.approved_by) if sheet.approved_by else None,"managerNote":sheet.manager_note,"adminUnlocked":bool(sheet.admin_unlocked),"totalHours":sum(float(e.get("hours",0)) for e in sheet.entries)}

def _current_week_start() -> date:
    today = utcnow().astimezone(TZ).date()
    return today - timedelta(days=today.weekday())

def _require_cdi(db, code):
    employee_row = _require_employee(db, code)
    if employee_row.contract_type != "CDI":
        fail(403, "CONTRACT_USES_CLOCKING", "Les salariés journaliers utilisent le pointage direct, pas les Timesheets.")
    return employee_row
def _require_employee(db, code):
    emp=db.get(Employee,code)
    if not emp: fail(404,"NOT_FOUND","Salarié introuvable.")
    return emp
@router.get('/me/timesheets')
def my_timesheets(user:User=Depends(employee),db:Session=Depends(get_db)):
    _require_cdi(db,user.employee_code)
    sheets=db.scalars(select(Timesheet).where(Timesheet.employee_code==user.employee_code).order_by(Timesheet.week_start.desc()).limit(52)).all()
    return [_timesheet_out(x) for x in sheets]
@router.put('/me/timesheets/{week_start}')
def save_my_timesheet(week_start:date,data:TimesheetSaveIn,user:User=Depends(employee),db:Session=Depends(get_db)):
    _require_cdi(db,user.employee_code)
    if week_start.weekday()!=0: fail(400,"VALIDATION_ERROR","La semaine doit commencer un lundi.")
    current_week = _current_week_start()
    if week_start < current_week: fail(409,"TIMESHEET_READ_ONLY","Les semaines passées sont disponibles uniquement en consultation.")
    from .store import lock_domain
    lock_domain(db,"timesheet",f"{user.employee_code}:{week_start.isoformat()}")
    sheet=db.scalar(select(Timesheet).where(Timesheet.employee_code==user.employee_code,Timesheet.week_start==week_start).with_for_update())
    if sheet and sheet.status not in {"DRAFT","RETURNED"}: fail(409,"TIMESHEET_LOCKED","Une feuille soumise ou approuvée ne peut plus être modifiée.")
    entries=[{"hours":float(e.hours),"note":(e.note or "").strip()} for e in data.entries]
    if not sheet: sheet=Timesheet(employee_code=user.employee_code,week_start=week_start,entries=entries,status="DRAFT");db.add(sheet)
    else: sheet.entries=entries;sheet.status="DRAFT";sheet.manager_note=None
    db.commit();db.refresh(sheet);return _timesheet_out(sheet)
@router.post('/me/timesheets/{week_start}/submit')
def submit_my_timesheet(week_start:date,user:User=Depends(employee),db:Session=Depends(get_db)):
    _require_cdi(db,user.employee_code)
    if week_start < _current_week_start(): fail(409,"TIMESHEET_READ_ONLY","Les semaines passées sont disponibles uniquement en consultation.")
    sheet=db.scalar(select(Timesheet).where(Timesheet.employee_code==user.employee_code,Timesheet.week_start==week_start).with_for_update())
    if not sheet: fail(404,"NOT_FOUND","Enregistrez d’abord votre feuille de temps.")
    if sheet.status not in {"DRAFT","RETURNED"}: fail(409,"TIMESHEET_LOCKED","Cette feuille a déjà été soumise.")
    if sum(float(e.get("hours",0)) for e in sheet.entries)<=0: fail(400,"VALIDATION_ERROR","Saisissez au moins une heure avant de soumettre.")
    sheet.status="SUBMITTED";sheet.submitted_at=utcnow();sheet.manager_note=None;db.commit();db.refresh(sheet);return _timesheet_out(sheet)
@router.get('/admin/timesheets')
def list_timesheets(status:str="SUBMITTED",employeeCode:str|None=None,from_:date|None=Query(None,alias="from"),to_:date|None=Query(None,alias="to"),user:User=Depends(admin),db:Session=Depends(get_db)):
    if status not in {"DRAFT","SUBMITTED","RETURNED","APPROVED","ALL"}: fail(400,"VALIDATION_ERROR","Filtre de statut invalide.")
    stmt=select(Timesheet).order_by(Timesheet.week_start.desc(),Timesheet.submitted_at.asc())
    if status!="ALL": stmt=stmt.where(Timesheet.status==status)
    if employeeCode: stmt=stmt.where(Timesheet.employee_code==employeeCode)
    if from_: stmt=stmt.where(Timesheet.week_start>=from_)
    if to_: stmt=stmt.where(Timesheet.week_start<=to_)
    result=[]
    for sh in db.scalars(stmt.limit(500)):
        result.append(_timesheet_out(sh,db.get(Employee,sh.employee_code)))
    return result
@router.post('/admin/timesheets/{sheet_id}/approve')
def approve_timesheet(sheet_id:UUID,user:User=Depends(admin),db:Session=Depends(get_db)):
    sheet=db.scalar(select(Timesheet).where(Timesheet.id==sheet_id).with_for_update())
    if not sheet: fail(404,"NOT_FOUND","Timesheet introuvable.")
    if sheet.status!="SUBMITTED": fail(409,"INVALID_TIMESHEET_STATE","Seules les feuilles soumises peuvent être validées.")
    sheet.status="APPROVED";sheet.approved_at=utcnow();sheet.approved_by=user.id;sheet.manager_note=None
    audit(db,user,"TIMESHEET_APPROVED",sheet.employee_code,f"Timesheet semaine {sheet.week_start.isoformat()} validée ({sum(float(e.get('hours',0)) for e in sheet.entries)} h)")
    db.commit();db.refresh(sheet);return _timesheet_out(sheet,db.get(Employee,sheet.employee_code))
@router.post('/admin/timesheets/{sheet_id}/return')
def return_timesheet(sheet_id:UUID,data:TimesheetRejectIn,user:User=Depends(admin),db:Session=Depends(get_db)):
    sheet=db.scalar(select(Timesheet).where(Timesheet.id==sheet_id).with_for_update())
    if not sheet: fail(404,"NOT_FOUND","Timesheet introuvable.")
    if sheet.status!="SUBMITTED": fail(409,"INVALID_TIMESHEET_STATE","Seules les feuilles soumises peuvent être renvoyées.")
    sheet.status="RETURNED";sheet.manager_note=data.reason.strip()
    audit(db,user,"TIMESHEET_RETURNED",sheet.employee_code,f"Timesheet semaine {sheet.week_start.isoformat()} renvoyée : {sheet.manager_note}")
    db.commit();db.refresh(sheet);return _timesheet_out(sheet,db.get(Employee,sheet.employee_code))
@router.get("/me/timesheets/prefill/{week_start}")
def prefill_timesheet(week_start:date,user:User=Depends(employee),db:Session=Depends(get_db)):
    _require_employee(db,user.employee_code)
    if week_start.weekday()!=0: fail(400,"VALIDATION_ERROR","La semaine doit commencer un lundi.")
    end=week_start+timedelta(days=7)
    rows=db.scalars(select(Attendance).where(Attendance.employee_code==user.employee_code,Attendance.entry_time>=datetime.combine(week_start,time.min,tzinfo=TZ),Attendance.entry_time<datetime.combine(end,time.min,tzinfo=TZ)).order_by(Attendance.entry_time)).all()
    suggested=[{"hours":0.0,"note":""} for _ in range(7)]
    sources=[{"date":(week_start+timedelta(days=i)).isoformat(),"hours":0.0,"attendanceIds":[]} for i in range(7)]
    for attendance in rows:
        day=(attendance.entry_time.astimezone(TZ).date()-week_start).days
        if 0<=day<7:
            hours=round((attendance.worked_minutes or 0)/60,2)
            suggested[day]["hours"]=round(suggested[day]["hours"]+hours,2)
            sources[day]["hours"]=suggested[day]["hours"]
            sources[day]["attendanceIds"].append(str(attendance.id))
    sheet=db.scalar(select(Timesheet).where(Timesheet.employee_code==user.employee_code,Timesheet.week_start==week_start))
    return {"weekStart":week_start.isoformat(),"entries":suggested,"sources":sources,"submittedEntries":sheet.entries if sheet else [],"differences":[]}
@router.put("/admin/timesheets/{sheet_id}")
def admin_edit_timesheet(sheet_id: UUID, data: TimesheetSaveIn, user: User = Depends(admin), db: Session = Depends(get_db)):
    sheet=db.scalar(select(Timesheet).where(Timesheet.id==sheet_id).with_for_update())
    if not sheet: fail(404,"NOT_FOUND","Timesheet introuvable.")
    if not sheet.admin_unlocked: fail(409,"TIMESHEET_LOCKED","Déverrouillez d'abord ce timesheet avec un motif.")
    sheet.entries=[{"hours":float(e.hours),"note":(e.note or "").strip()} for e in data.entries]
    sheet.status="RETURNED"; sheet.admin_unlocked=False
    audit(db,user,"TIMESHEET_ADMIN_EDITED",sheet.employee_code,f"Timesheet semaine {sheet.week_start.isoformat()} modifiée par l'administrateur")
    db.commit(); db.refresh(sheet)
    return _timesheet_out(sheet,db.get(Employee,sheet.employee_code))

@router.post("/admin/timesheets/{sheet_id}/unlock")
def unlock_timesheet(sheet_id:UUID,data:dict=Body(...),user:User=Depends(admin),db:Session=Depends(get_db)):
    sheet=db.scalar(select(Timesheet).where(Timesheet.id==sheet_id).with_for_update())
    if not sheet: fail(404,"NOT_FOUND","Timesheet introuvable.")
    reason=str(data.get("reason","")).strip()
    if not reason: fail(400,"VALIDATION_ERROR","Le motif de déverrouillage est obligatoire.")
    before={"status":sheet.status,"entries":sheet.entries}; sheet.status="RETURNED"; sheet.admin_unlocked=True; sheet.manager_note=reason
    audit(db,user,"TIMESHEET_UNLOCKED",sheet.employee_code,f"Unlock reason={reason}; before={before}; after={{'status':'RETURNED','entries':{sheet.entries}}}")
    db.commit();db.refresh(sheet);return _timesheet_out(sheet,db.get(Employee,sheet.employee_code))
@router.post('/payments',status_code=201)
def create_payment(data:PaymentIn,user:User=Depends(admin),db:Session=Depends(get_db)):
    from .store import lock_domain
    lock_domain(db,"salary",data.employeeCode)
    e=db.get(Employee,data.employeeCode)
    if not e:fail(404,"NOT_FOUND","Salarié introuvable.")
    db.scalar(select(Employee.employee_code).where(Employee.employee_code==data.employeeCode).with_for_update())
    if data.siteId and not db.get(Site,data.siteId): fail(404,"NOT_FOUND","Chantier introuvable.")
    if data.status=="PAYE":
        b=balance(db,data.employeeCode)
        if data.amount>b['due']:fail(422,"AMOUNT_EXCEEDS_DUE","Le montant dépasse le reste à payer.",{"due":b['due']})
    p=Payment(employee_code=data.employeeCode,amount=data.amount,note=data.note,payment_type=data.type,status=data.status,site_id=data.siteId,created_by=user.id);db.add(p);audit(db,user,"PAYMENT_CREATED",data.employeeCode,f"Paiement {data.amount} Ar; type={data.type}; statut={data.status}");db.commit();db.refresh(p);return payment_out(p,e)
def payment_out(p,e):return {"id":str(p.id),"employeeCode":p.employee_code,"employeeName":f"{e.first_name} {e.last_name}" if e else p.employee_code,"amount":p.amount,"note":p.note or "","date":p.created_at.astimezone(TZ).date().isoformat(),"createdAt":iso(p.created_at),"type":p.payment_type,"status":p.status,"siteId":str(p.site_id) if p.site_id else None}
@router.get('/payments')
def payments(employeeCode:str|None=None,from_:date|None=Query(None,alias="from"),to_:date|None=Query(None,alias="to"),type_:str|None=Query(None,alias="type"),status:str|None=None,siteId:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
    code=employeeCode
    stmt=select(Payment).where(Payment.deleted_at.is_(None)).order_by(Payment.created_at.desc())
    if code:stmt=stmt.where(Payment.employee_code==code)
    if from_: stmt=stmt.where(func.date(Payment.created_at)>=from_)
    if to_: stmt=stmt.where(func.date(Payment.created_at)<=to_)
    if type_:stmt=stmt.where(Payment.payment_type==type_)
    if status:
        if status not in {"PAYE","EN_ATTENTE","ANNULE"}:fail(400,"VALIDATION_ERROR","Statut de paiement invalide.")
        stmt=stmt.where(Payment.status==status)
    if siteId:stmt=stmt.where(Payment.site_id==parse_uuid(siteId,"chantier"))
    return [payment_out(p,db.get(Employee,p.employee_code)) for p in db.scalars(stmt)]
@router.patch("/payments/{payment_id}")
def edit_payment(payment_id:UUID,data:PaymentPatch,user:User=Depends(admin),db:Session=Depends(get_db)):
    p=db.scalar(select(Payment).where(Payment.id==payment_id).with_for_update())
    if not p or p.deleted_at is not None: fail(404,"NOT_FOUND","Paiement introuvable.")
    fields=data.model_fields_set
    before={"amount":p.amount,"note":p.note,"type":p.payment_type,"status":p.status,"siteId":str(p.site_id) if p.site_id else None}
    amount=data.amount if "amount" in fields else p.amount
    status=data.status if "status" in fields and data.status is not None else p.status
    if status=="PAYE":
        earned=int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==p.employee_code)) or 0)
        paid_other=int(db.scalar(select(func.coalesce(func.sum(Payment.amount),0)).where(Payment.employee_code==p.employee_code,Payment.deleted_at.is_(None),Payment.status=="PAYE",Payment.id!=p.id)) or 0)
        if amount>earned-paid_other:fail(422,"AMOUNT_EXCEEDS_DUE","Le montant dépasse le reste à payer.",{"due":max(0,earned-paid_other)})
    if "amount" in fields:p.amount=amount
    if "note" in fields:p.note=data.note
    if "type" in fields and data.type is not None:p.payment_type=data.type.strip()
    if "status" in fields and data.status is not None:p.status=data.status
    if "siteId" in fields:
        if data.siteId and not db.get(Site,data.siteId):fail(404,"NOT_FOUND","Chantier introuvable.")
        p.site_id=data.siteId
    after={"amount":p.amount,"note":p.note,"type":p.payment_type,"status":p.status,"siteId":str(p.site_id) if p.site_id else None}
    audit(db,user,"PAYMENT_UPDATED",p.employee_code,f"Paiement {p.id}: avant={before}; après={after}")
    db.commit();db.refresh(p);return payment_out(p,db.get(Employee,p.employee_code))
@router.delete('/payments/{payment_id}',status_code=204)
def soft_delete_payment(payment_id:str,data:dict=Body(...),user:User=Depends(admin),db:Session=Depends(get_db)):
    from uuid import UUID
    from .models import Payment
    try: pid=UUID(payment_id)
    except ValueError: fail(404,"NOT_FOUND","Paiement introuvable.")
    payment=db.get(Payment,pid)
    if not payment or payment.deleted_at is not None: fail(404,"NOT_FOUND","Paiement introuvable.")
    reason=str(data.get("reason","")).strip()
    if not reason: fail(400,"VALIDATION_ERROR","Le motif de suppression est obligatoire.")
    payment.deleted_at=utcnow(); payment.deleted_by=user.id; payment.deletion_reason=reason
    audit(db,user,"PAYMENT_SOFT_DELETED",payment.employee_code,f"Paiement {payment.amount} Ar supprimé (soft delete). Motif: {reason}")
    db.commit()
@router.get('/payments/deleted')
def deleted_payments(employeeCode:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
    stmt=select(Payment).where(Payment.deleted_at.is_not(None)).order_by(Payment.deleted_at.desc())
    if employeeCode: stmt=stmt.where(Payment.employee_code==employeeCode)
    result=[]
    for payment in db.scalars(stmt):
        item=payment_out(payment,db.get(Employee,payment.employee_code)); item.update(deletedAt=iso(payment.deleted_at),deletedBy=str(payment.deleted_by),deletionReason=payment.deletion_reason); result.append(item)
    return result
@router.get('/me/payments')
def my_payments(user:User=Depends(employee),db:Session=Depends(get_db)):
    stmt=select(Payment).where(Payment.employee_code==user.employee_code,Payment.deleted_at.is_(None)).order_by(Payment.created_at.desc())
    return [payment_out(p,db.get(Employee,p.employee_code)) for p in db.scalars(stmt)]
@router.get('/audit-logs')
def audit_logs(action:str|None=None,from_:str|None=Query(None,alias='from'),to_:str|None=Query(None,alias='to'),limit:int=Query(200,ge=1,le=1000),user:User=Depends(admin),db:Session=Depends(get_db)):
    from .models import AuditLog
    stmt=select(AuditLog).order_by(AuditLog.created_at.desc()).limit(limit)
    if action:stmt=stmt.where(AuditLog.action==action)
    if from_:stmt=stmt.where(AuditLog.created_at>=datetime.fromisoformat(from_.replace('Z','+00:00')))
    if to_:stmt=stmt.where(AuditLog.created_at<=datetime.fromisoformat(to_.replace('Z','+00:00')))
    return [{"id":str(x.id),"createdAt":iso(x.created_at),"userLabel":x.user_label,"action":x.action,"targetId":x.target_id,"summary":x.summary} for x in db.scalars(stmt)]

# from datetime import datetime, date, time, timedelta, timezone
# from zoneinfo import ZoneInfo
# from math import radians,sin,cos,asin,sqrt
# from uuid import UUID
# from fastapi import Body, APIRouter, Depends, Query, File, UploadFile
# from fastapi.responses import Response
# from pydantic import BaseModel, Field, field_validator
# from sqlalchemy import select, func, and_, or_
# from sqlalchemy.orm import Session, selectinload
# from .core import get_db, current_user, admin, employee, fail, employee_payload, iso, audit, hash_password, settings, tenant_singleton
# from .models import User, Employee, Workplace, EmployeeWorkplace, Attendance, AttendanceStatus, PunchSource, SalaryRecord, Payment, AppSettings, Role, Timesheet, Site, utcnow
# router=APIRouter(tags=["application"])
# TZ=ZoneInfo(settings.timezone_name)

# def auto_close_attendance_tick(db: Session, now: datetime | None = None) -> bool:
#     """Clôture les pointages restés ouverts à 17 h, heure locale, du lundi au vendredi.

#     La clôture utilise l'heure planifiée (pas l'heure tardive de reprise du serveur),
#     ce qui évite de rémunérer par erreur la soirée ou le week-end après un oubli.
#     """
#     from .store import lock_domain, remove, emit_after_commit

#     current = (now or utcnow()).astimezone(timezone.utc)
#     lock_domain(db, "attendance-auto-close", "weekday-17")
#     opened = db.scalars(
#         select(Attendance).where(Attendance.status == AttendanceStatus.EN_COURS).with_for_update()
#     ).all()
#     changed = False
#     for attendance in opened:
#         local_entry = attendance.entry_time.astimezone(TZ)
#         # Une session n'est jamais clôturée avant son propre jour ouvré à 17 h.
#         cutoff_local = datetime.combine(local_entry.date(), time(17, 0), tzinfo=TZ)
#         if local_entry.weekday() >= 5 or local_entry >= cutoff_local:
#             continue
#         cutoff_utc = cutoff_local.astimezone(timezone.utc)
#         if current < cutoff_utc:
#             continue
#         minutes = worked_minutes_between(attendance.entry_time, cutoff_utc)
#         workday = local_entry.date()
#         amount = calculate_daily_salary(db, attendance.employee_code, workday, minutes)
#         attendance.exit_time = cutoff_utc
#         attendance.status = AttendanceStatus.TERMINEE
#         attendance.worked_minutes = minutes
#         attendance.daily_salary = amount
#         # Le modèle ne possède pas encore de source AUTO dédiée; EMPLOYEE conserve
#         # la compatibilité de l'énumération actuelle. La session est clôturée serveur.
#         attendance.exit_source = PunchSource.EMPLOYEE
#         cumulative = int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount), 0)).where(
#             SalaryRecord.employee_code == attendance.employee_code
#         )) or 0)
#         db.add(SalaryRecord(
#             attendance_id=attendance.id,
#             employee_code=attendance.employee_code,
#             date=workday,
#             minutes=minutes,
#             amount=amount,
#             cumulative_salary=cumulative + amount,
#         ))
#         remove(db, "attendance_tracking", str(attendance.id))
#         changed = True
#     if changed:
#         emit_after_commit(db, {"type": "attendance.updated"})
#     return changed
# class EmployeeCreate(BaseModel):
#     employeeCode:str|None=None; firstName:str; lastName:str; email:str|None=None; phone:str|None=None; position:str|None=""; hireDate:date|None=None; address:str|None=None; baseDailySalary:int=Field(default=0,ge=0); contractType:str="JOURNALIER"; monthlySalary:int|None=Field(default=None,gt=0); departmentIds:list[str]=Field(min_length=1); password:str=Field(min_length=6)
#     @field_validator("contractType")
#     @classmethod
#     def valid_contract(cls,v):
#         if v not in {"JOURNALIER","CDI"}: raise ValueError("contractType doit être JOURNALIER ou CDI")
#         return v
# class EmployeePatch(BaseModel): firstName:str|None=None; lastName:str|None=None; email:str|None=None; phone:str|None=None; position:str|None=None; hireDate:date|None=None; address:str|None=None; baseDailySalary:int|None=Field(default=None,ge=0); contractType:str|None=None; monthlySalary:int|None=Field(default=None,gt=0); departmentIds:list[str]|None=None
# class ActiveIn(BaseModel): active:bool
# class PasswordUpdate(BaseModel): newPassword:str=Field(min_length=6)
# class WorkplaceIn(BaseModel): name:str; latitude:float=Field(ge=-90,le=90); longitude:float=Field(ge=-180,le=180); radiusMeters:int=Field(default=100,ge=1,le=100000); geofencingEnabled:bool=True
# class WorkplacePatch(BaseModel): name:str|None=None; latitude:float|None=Field(default=None,ge=-90,le=90); longitude:float|None=Field(default=None,ge=-180,le=180); radiusMeters:int|None=Field(default=None,ge=1,le=100000); geofencingEnabled:bool|None=None
# class Location(BaseModel): latitude:float=Field(ge=-90,le=90); longitude:float=Field(ge=-180,le=180); altitude:float|None=None; accuracy:float=Field(default=0,ge=0); address:str|None=None
# class ClockIn(BaseModel): workplaceId:UUID; location:Location
# class ClockOut(BaseModel): location:Location
# class AdminClockIn(BaseModel): employeeCode:str=Field(min_length=1,max_length=30); workplaceId:UUID
# class AdminClockOut(BaseModel): exitTime:datetime|None=None
# class PaymentIn(BaseModel):
#     employeeCode:str
#     amount:int=Field(gt=0)
#     note:str|None=None
#     type:str=Field(default="SALAIRE",min_length=1,max_length=50)
#     status:str=Field(default="PAYE")
#     siteId:UUID|None=None
#     @field_validator("status")
#     @classmethod
#     def valid_payment_status(cls,v):
#         if v not in {"PAYE","EN_ATTENTE","ANNULE"}: raise ValueError("Statut de paiement invalide")
#         return v
# class PaymentPatch(BaseModel):
#     amount:int|None=Field(default=None,gt=0)
#     note:str|None=None
#     type:str|None=Field(default=None,min_length=1,max_length=50)
#     status:str|None=None
#     siteId:UUID|None=None
#     @field_validator("status")
#     @classmethod
#     def valid_patch_payment_status(cls,v):
#         if v is not None and v not in {"PAYE","EN_ATTENTE","ANNULE"}: raise ValueError("Statut de paiement invalide")
#         return v
# class SettingsIn(BaseModel): dailySalary:int|None=Field(default=None,ge=0); normalWorkMinutes:int|None=Field(default=None,gt=0,le=1440); toleranceMinutes:int|None=Field(default=None,ge=0); normalEntryTime:str|None=None; presenceCheckEnabled:bool|None=None; presenceCheckIntervalMinutes:int|None=Field(default=None,ge=15,le=720); companyName:str|None=None; companyAddress:str|None=None; companyPhone:str|None=None; companyEmail:str|None=None; companyNif:str|None=None; companyStat:str|None=None; defaultTaxRate:float|None=Field(default=None,ge=0,le=100); documentFooter:str|None=None

# def workplace_out(w): return {"id":str(w.id),"name":w.name,"latitude":float(w.latitude),"longitude":float(w.longitude),"radiusMeters":w.radius_meters,"geofencingEnabled":w.geofencing_enabled}
# def haversine(lat1,lon1,lat2,lon2):
#     r=6371000; a=radians(lat2-lat1); b=radians(lon2-lon1); h=sin(a/2)**2+cos(radians(lat1))*cos(radians(lat2))*sin(b/2)**2
#     return 2*r*asin(sqrt(h))
# def day_bounds(now=None):
#     here=(now or utcnow()).astimezone(TZ); start=datetime.combine(here.date(),time.min,TZ).astimezone(timezone.utc); return here.date(),start,start+timedelta(days=1)
# def worked_minutes_between(start: datetime, end: datetime) -> int:
#     """Minutes écoulées moins le chevauchement avec la pause fixe 12:00–13:00 locale."""
#     if start.tzinfo is None:
#         start = start.replace(tzinfo=timezone.utc)
#     if end.tzinfo is None:
#         end = end.replace(tzinfo=timezone.utc)
#     start_utc, end_utc = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
#     elapsed = max(0, (end_utc - start_utc).total_seconds())
#     cursor = start_utc.astimezone(TZ).date()
#     last_day = end_utc.astimezone(TZ).date()
#     lunch_seconds = 0
#     while cursor <= last_day:
#         if cursor.weekday() < 5:
#             lunch_start = datetime.combine(cursor, time(12, 0), tzinfo=TZ).astimezone(timezone.utc)
#             lunch_end = datetime.combine(cursor, time(13, 0), tzinfo=TZ).astimezone(timezone.utc)
#             lunch_seconds += max(0, (min(end_utc, lunch_end) - max(start_utc, lunch_start)).total_seconds())
#         cursor += timedelta(days=1)
#     return max(0, round((elapsed - lunch_seconds) / 60))

# def clamp_employee_exit_to_schedule(start: datetime, end: datetime) -> datetime:
#     """Pour une sortie tardive, ne jamais compter après 17 h le jour ouvré de l'entrée."""
#     local_start = start.astimezone(TZ)
#     local_end = end.astimezone(TZ)
#     cutoff = datetime.combine(local_start.date(), time(17, 0), tzinfo=TZ)
#     if local_start.weekday() < 5 and local_start < cutoff and local_end >= cutoff:
#         return cutoff.astimezone(timezone.utc)
#     return end
# def gps(w,loc):
#     distance=round(haversine(float(w.latitude),float(w.longitude),loc.latitude,loc.longitude),1); within=distance<=w.radius_meters
#     return {"employeeLatitude":loc.latitude,"employeeLongitude":loc.longitude,"departmentLatitude":float(w.latitude),"departmentLongitude":float(w.longitude),"withinRadius":within,"distance":distance,"radiusMeters":w.radius_meters}
# def att_out(a,db,with_names=False):
#     emp=db.get(Employee,a.employee_code); w=db.get(Workplace,a.workplace_id) if a.workplace_id else None
#     from .store import rows
#     site=next((x for x in rows(db,"sites") if x.get("id")==str(a.site_id)),None) if a.site_id else None
#     result={"id":str(a.id),"employeeCode":a.employee_code,"workDate":a.entry_time.astimezone(TZ).date().isoformat(),"workplaceId":str(a.workplace_id) if a.workplace_id else None,"departmentName":a.department_name,"siteId":str(a.site_id) if a.site_id else None,"status":a.status.value,"entryTime":iso(a.entry_time),"exitTime":iso(a.exit_time),"workedMinutes":a.worked_minutes,"dailySalary":a.daily_salary,"entrySource":a.entry_source.value,"exitSource":a.exit_source.value if a.exit_source else None,"entryLocation":a.entry_location,"exitLocation":a.exit_location,"entryGpsCheck":a.entry_gps_check,"exitGpsCheck":a.exit_gps_check}
#     if with_names:
#         result.update(employeeName=f"{emp.first_name} {emp.last_name}" if emp else "",siteName=site.get("name") if site else None)
#         cfg=tenant_singleton(db,AppSettings,1)
#         tolerance=int(cfg.tolerance_minutes if cfg else 10)
#         entry_time=(cfg.normal_entry_time if cfg else "08:00")
#         try:
#             hh,mm=map(int,entry_time.split(":")); scheduled=datetime.combine(a.entry_time.astimezone(TZ).date(),time(hh,mm),tzinfo=TZ)
#             result["isLate"]=(a.entry_time.astimezone(TZ)>scheduled+timedelta(minutes=tolerance))
#         except (ValueError,AttributeError): result["isLate"]=False
#     return result
# def balance(db,code):
#     earned=db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==code)) or 0
#     paid=db.scalar(select(func.coalesce(func.sum(Payment.amount),0)).where(Payment.employee_code==code,Payment.deleted_at.is_(None),Payment.status=="PAYE")) or 0
#     return {"earned":int(earned),"paid":int(paid),"due":int(earned-paid)}
# def ensure_employee_access(user,code):
#     if user.role==Role.employee and user.employee_code!=code: fail(403,"FORBIDDEN","Accès réservé à vos données.")

# def parse_uuid(value,label="identifiant"):
#     try:return UUID(str(value))
#     except (ValueError,TypeError,AttributeError):fail(400,"VALIDATION_ERROR",f"Le {label} est invalide.")

# def check_workplace(db,code,wid):
#     try: parsed=UUID(str(wid))
#     except (ValueError,TypeError,AttributeError): fail(400,"VALIDATION_ERROR","Identifiant du lieu invalide.")
#     w=db.get(Workplace,parsed)
#     if not w: fail(404,"NOT_FOUND","Lieu de travail introuvable.")
#     if not db.get(Employee,code) or not any(str(x.id)==str(w.id) for x in db.get(Employee,code).workplaces): fail(422,"DEPARTMENT_NOT_ALLOWED","Vous n'êtes pas autorisé à pointer sur ce lieu.")
#     return w

# def calculate_daily_salary(db,code,work_date,minutes):
#     e=db.get(Employee,code); st=work_date
#     prev=db.scalars(select(SalaryRecord.minutes).where(SalaryRecord.employee_code==code,SalaryRecord.date==st)).all(); all_minutes=sum(prev)+minutes
#     cfg=tenant_singleton(db,AppSettings,1); normal=cfg.normal_work_minutes if cfg else 480
#     from math import floor
#     total=floor(e.base_daily_salary*min(all_minutes,normal)/normal+0.5) if normal else 0
#     previously=sum(db.scalars(select(SalaryRecord.amount).where(SalaryRecord.employee_code==code,SalaryRecord.date==st)).all())
#     return max(0,total-previously)

# @router.get('/employees')
# def employees(active:bool|None=None,q:str|None=None,departmentId:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
#     stmt=select(Employee).options(selectinload(Employee.workplaces)).order_by(Employee.last_name,Employee.first_name)
#     if active is not None: stmt=stmt.where(Employee.active==active)
#     if q: stmt=stmt.where((Employee.first_name.ilike(f"%{q}%"))|(Employee.last_name.ilike(f"%{q}%"))|(Employee.employee_code.ilike(f"%{q}%")))
#     if departmentId: stmt=stmt.join(Employee.workplaces).where(Workplace.id==parse_uuid(departmentId,"lieu de travail"))
#     return [employee_payload(e,db) for e in db.scalars(stmt).unique()]
# @router.get('/employees/{code}')
# def get_employee(code:str,user:User=Depends(current_user),db:Session=Depends(get_db)):
#     ensure_employee_access(user,code); e=db.scalar(select(Employee).options(selectinload(Employee.workplaces)).where(Employee.employee_code==code))
#     if not e: fail(404,"NOT_FOUND","Salarié introuvable.")
#     return employee_payload(e,db)
# @router.get('/me/employee')
# def my_employee(user:User=Depends(employee),db:Session=Depends(get_db)): return get_employee(user.employee_code,user,db)
# @router.post('/employees',status_code=201)
# def create_employee(data:EmployeeCreate,user:User=Depends(admin),db:Session=Depends(get_db)):
#     seq=db.execute(__import__("sqlalchemy").text("SELECT nextval('employee_number_seq')")).scalar_one()
#     employee_number=f"ID-{seq:03d}"
#     # Nouveau formulaire: aucun code public n'est demandé. Les clients antérieurs
#     # peuvent encore transmettre un code de connexion existant sans le réécrire.
#     code=(data.employeeCode or "").strip() or employee_number
#     if len(code)>30: fail(400,"VALIDATION_ERROR","Le code de connexion est limité à 30 caractères.")
#     if not data.firstName.strip() or not data.lastName.strip(): fail(400,"VALIDATION_ERROR","Le prénom et le nom sont obligatoires.")
#     if db.scalar(select(Employee.employee_code).where(func.lower(Employee.employee_code)==code.lower())): fail(409,"EMPLOYEE_CODE_TAKEN","Cet identifiant est déjà utilisé par un autre salarié.")
#     ws=[]
#     for wid in data.departmentIds:
#         w=db.get(Workplace,parse_uuid(wid,"lieu de travail"))
#         if not w: fail(400,"VALIDATION_ERROR","Un lieu de travail est invalide.")
#         ws.append(w)
#     email=data.email.strip().lower() if data.email and data.email.strip() else None
#     if email and db.scalar(select(User.id).where(func.lower(User.email)==email)): fail(409,"EMAIL_TAKEN","Cette adresse e-mail est déjà utilisée.")
#     if data.contractType=="CDI" and not data.monthlySalary: fail(400,"VALIDATION_ERROR","Le salaire mensuel est obligatoire pour un contrat CDI.")
#     e=Employee(employee_code=code,employee_number=employee_number,first_name=data.firstName.strip(),last_name=data.lastName.strip(),email=email,phone=data.phone,position=data.position or "",hire_date=data.hireDate,address=data.address,base_daily_salary=data.baseDailySalary,contract_type=data.contractType,monthly_salary=data.monthlySalary,workplaces=ws)
#     db.add(e); db.flush(); db.add(User(role=Role.employee,employee_code=code,email=email,password_hash=hash_password(data.password))); audit(db,user,"EMPLOYEE_CREATED",code,f"Salarié {e.first_name} {e.last_name} ({code}) créé"); db.commit(); return employee_payload(e,db)
# @router.patch('/employees/{code}')
# def patch_employee(code:str,data:EmployeePatch,user:User=Depends(admin),db:Session=Depends(get_db)):
#     from .store import lock_domain
#     lock_domain(db,"employees",code)
#     e=db.get(Employee,code)
#     if not e: fail(404,"NOT_FOUND","Salarié introuvable.")
#     account=db.scalar(select(User).where(User.employee_code==code))
#     fields=data.model_fields_set
#     for field,key in [("firstName","first_name"),("lastName","last_name"),("email","email"),("phone","phone"),("position","position"),("hireDate","hire_date"),("address","address"),("baseDailySalary","base_daily_salary"),("contractType","contract_type"),("monthlySalary","monthly_salary")]:
#         if field in fields:
#             v=getattr(data,field)
#             if field in ("firstName","lastName") and (v is None or not v.strip()): fail(400,"VALIDATION_ERROR","Le prénom et le nom ne peuvent pas être vides.")
#             if field=="baseDailySalary" and v is None: fail(400,"VALIDATION_ERROR","Le salaire journalier ne peut pas être nul.")
#             if field=="email":
#                 email=v.strip().lower() if v and v.strip() else None
#                 if email and db.scalar(select(User.id).where(func.lower(User.email)==email,User.id!=account.id if account else True)): fail(409,"EMAIL_TAKEN","Cette adresse e-mail est déjà utilisée.")
#                 e.email=email
#                 if account: account.email=email
#             else: setattr(e,key,v.strip() if field in ("firstName","lastName") else (v or "" if field=="position" else v))
#     if "contractType" in fields and data.contractType not in {"JOURNALIER","CDI"}: fail(400,"VALIDATION_ERROR","Le type de contrat doit être JOURNALIER ou CDI.")
#     if e.contract_type=="CDI" and not e.monthly_salary: fail(400,"VALIDATION_ERROR","Le salaire mensuel est obligatoire pour un contrat CDI.")
#     if "departmentIds" in fields:
#         if data.departmentIds is None: fail(400,"VALIDATION_ERROR","Au moins un lieu de travail est requis.")
#         if not data.departmentIds: fail(400,"VALIDATION_ERROR","Au moins un lieu de travail est requis.")
#         selected=[db.get(Workplace,parse_uuid(i,"lieu de travail")) for i in data.departmentIds]
#         if any(w is None for w in selected): fail(400,"VALIDATION_ERROR","Un lieu de travail est invalide.")
#         e.workplaces=selected
#     audit(db,user,"EMPLOYEE_UPDATED",code,"Fiche salarié modifiée");db.commit();return employee_payload(e,db)
# @router.patch('/employees/{code}/active',status_code=204)
# def active_employee(code:str,data:ActiveIn,user:User=Depends(admin),db:Session=Depends(get_db)):
#     from .store import lock_domain
#     lock_domain(db,"employees",code)
#     e=db.get(Employee,code); u=db.scalar(select(User).where(User.employee_code==code))
#     if not e or not u:fail(404,"NOT_FOUND","Salarié introuvable.")
#     e.active=data.active;u.active=data.active;u.token_version+=1
#     if not data.active: db.execute(__import__('sqlalchemy').update(__import__('app.models',fromlist=['RefreshToken']).RefreshToken).where(__import__('app.models',fromlist=['RefreshToken']).RefreshToken.user_id==u.id).values(revoked_at=utcnow()))
#     audit(db,user,"EMPLOYEE_ENABLED" if data.active else "EMPLOYEE_DISABLED",code,"Statut du salarié modifié");uid=str(u.id);db.commit()
#     if not data.active:
#         from .store import emit_after_commit
#         emit_after_commit(db,{"type":"session.revoked"},{uid})
# @router.put('/employees/{code}/password',status_code=204)
# def employee_password(code:str,data:PasswordUpdate,user:User=Depends(admin),db:Session=Depends(get_db)):
#     from .store import lock_domain
#     lock_domain(db,"employees",code)
#     u=db.scalar(select(User).where(User.employee_code==code))
#     if not u:fail(404,"NOT_FOUND","Salarié introuvable.")
#     u.password_hash=hash_password(data.newPassword);u.token_version+=1
#     from .models import RefreshToken
#     db.execute(__import__('sqlalchemy').update(RefreshToken).where(RefreshToken.user_id==u.id).values(revoked_at=utcnow()))
#     audit(db,user,"EMPLOYEE_PASSWORD_CHANGED",code,"Mot de passe de salarié modifié");uid=str(u.id);db.commit()
#     from .store import emit_after_commit
#     emit_after_commit(db,{"type":"session.revoked"},{uid})
# @router.delete('/employees/{code}',status_code=204)
# def delete_employee(code:str,user:User=Depends(admin),db:Session=Depends(get_db)):
#     from .store import lock_domain
#     lock_domain(db,"employees",code)
#     e=db.get(Employee,code)
#     if not e:fail(404,"NOT_FOUND","Salarié introuvable.")
#     if db.scalar(select(Attendance.id).where(Attendance.employee_code==code).limit(1)) or db.scalar(select(Payment.id).where(Payment.employee_code==code).limit(1)):fail(409,"HAS_HISTORY","Ce salarié possède un historique. Désactivez-le plutôt.")
#     u=db.scalar(select(User).where(User.employee_code==code))
#     if u:
#         from .store import rows,save,remove
#         uid=str(u.id)
#         for chat in rows(db,"chats"):
#             if chat.get("directUserId")==uid:
#                 chat_id=str(chat.get("id"))
#                 for m in rows(db,"messages"):
#                     if m.get("chatId")==chat_id: remove(db,"messages",str(m.get("id")))
#                 for r in rows(db,"reads"):
#                     if r.get("chatId")==chat_id: remove(db,"reads",f"{chat_id}:{r.get('userId')}")
#                 remove(db,"chats",chat_id)
#             elif uid in chat.get("memberIds",[]):
#                 chat["memberIds"]=[x for x in chat.get("memberIds",[]) if x!=uid];save(db,"chats",chat,str(chat["id"]))
#         for domain in ("site_members","leaves","attendance_tracking"):
#             for item in rows(db,domain):
#                 if item.get("employeeCode")==code or (domain=="attendance_tracking" and item.get("employeeCode")==code):remove(db,domain,str(item.get("id") or item.get("attendanceId")))
#     else: uid=None
#     audit(db,user,"EMPLOYEE_DELETED",code,f"Salarié {e.first_name} {e.last_name} ({code}) supprimé");db.delete(e);db.commit()
#     if uid:
#         from .store import emit_after_commit
#         emit_after_commit(db,{"type":"session.revoked"},{uid})
# @router.get('/employees/{code}/balance')
# def employee_balance(code:str,user:User=Depends(current_user),db:Session=Depends(get_db)):ensure_employee_access(user,code);return balance(db,code)
# @router.get('/me/balance')
# def my_balance(user:User=Depends(employee),db:Session=Depends(get_db)):return balance(db,user.employee_code)

# @router.put("/employees/{code}/photo")
# async def update_employee_photo(code: str, file: UploadFile = File(...), user: User = Depends(admin), db: Session = Depends(get_db)):
#     e = db.get(Employee, code)
#     if not e: fail(404, "NOT_FOUND", "Salarié introuvable.")
#     if file.content_type not in {"image/jpeg", "image/png", "image/webp"}: fail(400, "VALIDATION_ERROR", "La photo doit être au format JPEG, PNG ou WebP.")
#     data = await file.read()
#     if not data or len(data) > 2 * 1024 * 1024: fail(400, "VALIDATION_ERROR", "La photo est obligatoire et ne doit pas dépasser 2 Mo.")
#     import base64
#     e.photo_url = f"data:{file.content_type};base64," + base64.b64encode(data).decode("ascii")
#     audit(db, user, "EMPLOYEE_PHOTO_UPDATED", code, "Photo du salarié mise à jour")
#     db.commit(); db.refresh(e)
#     return employee_payload(e, db)

# @router.get('/workplaces')
# def workplaces(user:User=Depends(current_user),db:Session=Depends(get_db)):
#     stmt=select(Workplace).order_by(Workplace.name)
#     if user.role==Role.employee:
#         employee_row=db.get(Employee,user.employee_code)
#         if not employee_row:return []
#         return [workplace_out(w) for w in employee_row.workplaces]
#     return [workplace_out(w) for w in db.scalars(stmt)]
# @router.post('/workplaces',status_code=201)
# def create_workplace(data:WorkplaceIn,user:User=Depends(admin),db:Session=Depends(get_db)):
#     w=Workplace(name=data.name,latitude=data.latitude,longitude=data.longitude,radius_meters=data.radiusMeters,geofencing_enabled=data.geofencingEnabled);db.add(w);db.flush();audit(db,user,"WORKPLACE_CREATED",w.id,w.name);db.commit();return workplace_out(w)
# @router.patch('/workplaces/{wid}')
# def update_workplace(wid:str,data:WorkplacePatch,user:User=Depends(admin),db:Session=Depends(get_db)):
#     from .store import lock_domain
#     lock_domain(db,"workplaces",wid)
#     w=db.get(Workplace,parse_uuid(wid,"lieu de travail"));
#     if not w:fail(404,"NOT_FOUND","Lieu de travail introuvable.")
#     for src,dst in [("name","name"),("latitude","latitude"),("longitude","longitude"),("radiusMeters","radius_meters"),("geofencingEnabled","geofencing_enabled")]:
#         if src in data.model_fields_set:
#             value=getattr(data,src)
#             if value is None: fail(400,"VALIDATION_ERROR",f"Le champ {src} ne peut pas être nul.")
#             if src=="name" and not value.strip(): fail(400,"VALIDATION_ERROR","Le nom du lieu est obligatoire.")
#             setattr(w,dst,value.strip() if src=="name" else value)
#     audit(db,user,"WORKPLACE_UPDATED",w.id,w.name);db.commit();return workplace_out(w)
# @router.delete('/workplaces/{wid}',status_code=204)
# def delete_workplace(wid:str,user:User=Depends(admin),db:Session=Depends(get_db)):
#     from .store import lock_domain,rows,save
#     lock_domain(db,"workplaces",wid)
#     w=db.get(Workplace,parse_uuid(wid,"lieu de travail"));
#     if not w:fail(404,"NOT_FOUND","Lieu de travail introuvable.")
#     for site in rows(db,"sites"):
#         if site.get("workplaceId")==str(w.id): site["workplaceId"]=None;save(db,"sites",site,str(site["id"]))
#     audit(db,user,"WORKPLACE_DELETED",w.id,w.name);db.delete(w);db.commit()
# @router.get('/settings')
# def get_settings(user:User=Depends(current_user),db:Session=Depends(get_db)):
#     s=tenant_singleton(db,AppSettings,1)
#     if not s:return {"dailySalary":20000,"normalWorkMinutes":480,"toleranceMinutes":10,"normalEntryTime":"08:00","presenceCheckEnabled":True,"presenceCheckIntervalMinutes":60,"companyName":"","companyAddress":"","companyPhone":"","companyEmail":"","companyNif":"","companyStat":"","defaultTaxRate":0,"documentFooter":""}
#     return settings_out(s)
# def settings_out(s):return {"dailySalary":s.daily_salary,"normalWorkMinutes":s.normal_work_minutes,"toleranceMinutes":s.tolerance_minutes,"normalEntryTime":s.normal_entry_time,"presenceCheckEnabled":s.presence_check_enabled,"presenceCheckIntervalMinutes":s.presence_check_interval_minutes,"companyName":s.company_name or "","companyAddress":s.company_address or "","companyPhone":s.company_phone or "","companyEmail":s.company_email or "","companyNif":s.company_nif or "","companyStat":s.company_stat or "","defaultTaxRate":float(s.default_tax_rate or 0),"documentFooter":s.document_footer or ""}
# @router.put('/settings')
# def put_settings(data:SettingsIn,user:User=Depends(admin),db:Session=Depends(get_db)):
#     s=tenant_singleton(db,AppSettings,1) or AppSettings(id=1);db.add(s)
#     for a,b in [("dailySalary","daily_salary"),("normalWorkMinutes","normal_work_minutes"),("toleranceMinutes","tolerance_minutes"),("normalEntryTime","normal_entry_time"),("presenceCheckEnabled","presence_check_enabled"),("presenceCheckIntervalMinutes","presence_check_interval_minutes"),("companyName","company_name"),("companyAddress","company_address"),("companyPhone","company_phone"),("companyEmail","company_email"),("companyNif","company_nif"),("companyStat","company_stat"),("defaultTaxRate","default_tax_rate"),("documentFooter","document_footer")]:
#         if a in data.model_fields_set:
#             value=getattr(data,a)
#             if value is None and not (a.startswith("company") or a=="documentFooter"):
#                 fail(400,"VALIDATION_ERROR",f"Le champ {a} ne peut pas être nul.")
#             if a=="normalEntryTime" and value is not None:
#                 try: datetime.strptime(value,"%H:%M")
#                 except ValueError: fail(400,"VALIDATION_ERROR","Heure d'entrée invalide (HH:mm).")
#             if a.startswith("company") or a=="documentFooter": value=value or ""
#             setattr(s,b,value)
#     audit(db,user,"SETTINGS_UPDATED",1,"Paramètres modifiés");db.commit();return settings_out(s)

# @router.post('/attendance/clock-in')
# def clock_in(data:ClockIn,user:User=Depends(employee),db:Session=Depends(get_db)):
#     code=user.employee_code
#     emp=db.get(Employee,code)
#     if emp and emp.contract_type=="CDI": fail(403,"CONTRACT_USES_TIMESHEET","Le contrat CDI utilise le Timesheet hebdomadaire, pas le pointage direct.")
#     from .store import lock_domain
#     lock_domain(db,"attendance",code)
#     if db.scalar(select(Attendance.id).where(Attendance.employee_code==code,Attendance.status==AttendanceStatus.EN_COURS)):fail(409,"ALREADY_CLOCKED_IN","Vous avez déjà un pointage en cours.")
#     w=check_workplace(db,code,data.workplaceId);check=gps(w,data.location)
#     if w.geofencing_enabled and not check['withinRadius']:fail(422,"GPS_OUT_OF_RANGE","Pointage refusé — vous êtes en dehors du rayon autorisé.",{"distance":check['distance'],"radiusMeters":w.radius_meters})
#     at=Attendance(employee_code=code,workplace_id=w.id,department_name=w.name,status=AttendanceStatus.EN_COURS,entry_time=utcnow(),entry_source=PunchSource.EMPLOYEE,entry_location=data.location.model_dump(),entry_gps_check=check)
#     from .sites_api import _effective_site_id
#     site_id=_effective_site_id(db,w.id,at.entry_time,None)
#     if site_id:
#         try: at.site_id=UUID(site_id)
#         except (ValueError,TypeError): pass
#     db.add(at);db.commit();db.refresh(at)
#     from .store import emit_after_commit
#     emit_after_commit(db,{"type":"attendance.updated"})
#     return {"attendance":att_out(at,db),"gpsCheck":check}
# @router.post('/attendance/clock-out')
# def clock_out(data:ClockOut,user:User=Depends(employee),db:Session=Depends(get_db)):
#     from .store import lock_domain
#     lock_domain(db,"attendance",user.employee_code)
#     at=db.scalar(select(Attendance).where(Attendance.employee_code==user.employee_code,Attendance.status==AttendanceStatus.EN_COURS).with_for_update())
#     if not at:fail(409,"NO_OPEN_SESSION","Aucun pointage en cours.")
#     w=db.get(Workplace,at.workplace_id) if at.workplace_id else None; check=gps(w,data.location) if w else {"withinRadius":True,"distance":0,"radiusMeters":0,"location":data.location.model_dump()}
#     now=clamp_employee_exit_to_schedule(at.entry_time,utcnow());mins=worked_minutes_between(at.entry_time,now);workday=at.entry_time.astimezone(TZ).date();amount=calculate_daily_salary(db,user.employee_code,workday,mins)
#     at.exit_time=now;at.status=AttendanceStatus.TERMINEE;at.worked_minutes=mins;at.daily_salary=amount;at.exit_source=PunchSource.EMPLOYEE;at.exit_location=data.location.model_dump();at.exit_gps_check=check
#     prev=int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==user.employee_code)) or 0);db.add(SalaryRecord(attendance_id=at.id,employee_code=user.employee_code,date=workday,minutes=mins,amount=amount,cumulative_salary=prev+amount))
#     from .store import emit_after_commit, remove
#     remove(db,"attendance_tracking",str(at.id))
#     db.commit()
#     emit_after_commit(db,{"type":"attendance.updated"})
#     return {"workedMinutes":mins,"dailySalary":amount,"gpsCheck":check}
# @router.get('/me/attendance/today')
# def today_att(user:User=Depends(employee),db:Session=Depends(get_db)):
#     d,start,end=day_bounds()
#     rows=db.scalars(select(Attendance).where(
#         Attendance.employee_code==user.employee_code,
#         or_(and_(Attendance.entry_time>=start,Attendance.entry_time<end), Attendance.status==AttendanceStatus.EN_COURS)
#     ).order_by(Attendance.entry_time)).all()
#     return [att_out(a,db) for a in rows]
# @router.get('/me/attendance')
# def my_att(limit:int=Query(60,ge=1,le=300),user:User=Depends(employee),db:Session=Depends(get_db)):
#     rows=db.scalars(select(Attendance).where(Attendance.employee_code==user.employee_code).order_by(Attendance.entry_time.desc()).limit(limit)).all();return [att_out(a,db) for a in rows]
# def _attendance_stmt(date_:str|None,from_:str|None,to_:str|None,employeeCode:str|None,siteId:str|None,status:str|None):
#     stmt=select(Attendance)
#     def valid_day(v,label):
#         try:return date.fromisoformat(v)
#         except (ValueError,TypeError):fail(400,"VALIDATION_ERROR",f"La date {label} est invalide.")
#     if date_ and (from_ or to_): fail(400,"VALIDATION_ERROR","Utilisez date ou from/to, pas les deux.")
#     if date_:
#         target=valid_day(date_,"date"); ds=datetime.combine(target,time.min,TZ).astimezone(timezone.utc); de=datetime.combine(target+timedelta(days=1),time.min,TZ).astimezone(timezone.utc);stmt=stmt.where(Attendance.entry_time>=ds,Attendance.entry_time<de)
#     if from_:
#         target=valid_day(from_,"from"); ds=datetime.combine(target,time.min,TZ).astimezone(timezone.utc);stmt=stmt.where(Attendance.entry_time>=ds)
#     if to_:
#         target=valid_day(to_,"to"); de=datetime.combine(target+timedelta(days=1),time.min,TZ).astimezone(timezone.utc);stmt=stmt.where(Attendance.entry_time<de)
#     if from_ and to_ and valid_day(from_,"from")>valid_day(to_,"to"): fail(400,"VALIDATION_ERROR","La date from doit précéder to.")
#     if employeeCode: stmt=stmt.where(Attendance.employee_code==employeeCode)
#     if siteId: stmt=stmt.where(Attendance.site_id==parse_uuid(siteId,"chantier"))
#     if status:
#         status=status.upper()
#         if status not in {x.value for x in AttendanceStatus}: fail(400,"VALIDATION_ERROR","Statut de présence invalide.")
#         stmt=stmt.where(Attendance.status==AttendanceStatus(status))
#     return stmt

# @router.get('/attendance')
# def list_att(date_:str|None=Query(None,alias='date'),from_:str|None=Query(None,alias='from'),to_:str|None=Query(None,alias='to'),employeeCode:str|None=None,siteId:str|None=None,status:str|None=None,limit:int=Query(500,ge=1,le=1000),user:User=Depends(admin),db:Session=Depends(get_db)):
#     stmt=_attendance_stmt(date_,from_,to_,employeeCode,siteId,status).order_by(Attendance.entry_time.asc()).limit(limit)
#     return [att_out(a,db,True) for a in db.scalars(stmt)]

# @router.get('/attendance/calendar')
# def attendance_calendar(employeeCode: str, month: str, user: User = Depends(admin), db: Session = Depends(get_db)):
#     try:
#         first = date.fromisoformat(month + "-01"); next_month = date(first.year + (first.month == 12), 1 if first.month == 12 else first.month + 1, 1)
#     except ValueError: fail(400, "VALIDATION_ERROR", "Le mois doit être au format YYYY-MM.")
#     if not db.get(Employee, employeeCode): fail(404, "NOT_FOUND", "Salarié introuvable.")
#     start = datetime.combine(first, time.min, TZ).astimezone(timezone.utc); end = datetime.combine(next_month, time.min, TZ).astimezone(timezone.utc)
#     sessions = db.scalars(select(Attendance).where(Attendance.employee_code == employeeCode, Attendance.entry_time >= start, Attendance.entry_time < end)).all(); by_day = {}
#     for a in sessions:
#         day=a.entry_time.astimezone(TZ).date().isoformat(); local_hour=a.entry_time.astimezone(TZ).hour; by_day.setdefault(day,{"workedMinutes":0,"sessions":0,"morning":False,"afternoon":False}); by_day[day]["workedMinutes"] += int(a.worked_minutes or 0); by_day[day]["sessions"] += 1; by_day[day]["morning"] |= local_hour < 13; by_day[day]["afternoon"] |= local_hour >= 13
#     days=[]; cursor=first
#     while cursor < next_month:
#         item=by_day.get(cursor.isoformat(),{"workedMinutes":0,"sessions":0,"morning":False,"afternoon":False}); minutes=item["workedMinutes"]; status="FULL" if minutes>=360 else ("MORNING" if item.get("morning") and not item.get("afternoon") else ("AFTERNOON" if item.get("afternoon") else "NONE"))
#         days.append({"date":cursor.isoformat(),"status":status,"workedMinutes":minutes,"sessions":item["sessions"]}); cursor += timedelta(days=1)
#     return {"employeeCode":employeeCode,"month":month,"days":days}

# @router.get('/attendance/totals')
# def attendance_totals(date_:str|None=Query(None,alias='date'),from_:str|None=Query(None,alias='from'),to_:str|None=Query(None,alias='to'),employeeCode:str|None=None,siteId:str|None=None,status:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
#     stmt=_attendance_stmt(date_,from_,to_,employeeCode,siteId,status)
#     rows=db.scalars(stmt.order_by(Attendance.entry_time)).all(); grouped={}
#     for a in rows:
#         key=(a.employee_code,a.entry_time.astimezone(TZ).date().isoformat())
#         if key not in grouped:
#             emp=db.get(Employee,a.employee_code); grouped[key]={"employeeCode":a.employee_code,"employeeName":f"{emp.first_name} {emp.last_name}" if emp else a.employee_code,"date":key[1],"totalMinutes":0}
#         grouped[key]["totalMinutes"]+=int(a.worked_minutes or 0)
#     result=list(grouped.values())
#     for x in result:x["totalHours"]=round(x["totalMinutes"]/60,2)
#     return result
# @router.post('/admin/attendance/clock-in')
# def admin_clock_in(data:AdminClockIn,user:User=Depends(admin),db:Session=Depends(get_db)):
#     code=data.employeeCode.strip(); emp=db.get(Employee,code)
#     if not emp:fail(404,"NOT_FOUND","Salarié introuvable.")
#     if emp.contract_type=="CDI": fail(403,"CONTRACT_USES_TIMESHEET","Le contrat CDI utilise le Timesheet hebdomadaire, pas le pointage direct.")
#     if not emp.active:fail(422,"ACCOUNT_DISABLED","Ce salarié est désactivé.")
#     from .store import lock_domain
#     lock_domain(db,"attendance",code)
#     w=db.get(Workplace,data.workplaceId)
#     if not w:fail(404,"NOT_FOUND","Lieu de travail introuvable.")
#     if db.scalar(select(Attendance.id).where(Attendance.employee_code==code,Attendance.status==AttendanceStatus.EN_COURS)):fail(409,"ALREADY_CLOCKED_IN","Ce salarié a déjà un pointage en cours.")
#     a=Attendance(employee_code=code,workplace_id=w.id,department_name=w.name,entry_time=utcnow(),entry_source=PunchSource.ADMIN)
#     from .store import emit_after_commit
#     from .sites_api import _effective_site_id
#     site_id=_effective_site_id(db,w.id,a.entry_time,None)
#     if site_id:
#         try:a.site_id=UUID(site_id)
#         except (ValueError,TypeError):pass
#     db.add(a);db.flush();audit(db,user,"ATTENDANCE_CREATED",a.id,f"Pointage démarré à distance pour {emp.first_name} {emp.last_name} ({w.name})");attendance_id=str(a.id);db.commit();emit_after_commit(db,{"type":"attendance.updated"});return {"id":attendance_id}
# @router.post('/admin/attendance/{aid}/clock-out')
# def admin_clock_out(aid:UUID,data:AdminClockOut,user:User=Depends(admin),db:Session=Depends(get_db)):
#     a=db.get(Attendance,aid);
#     if not a:fail(404,"NOT_FOUND","Pointage introuvable.")
#     from .store import lock_domain
#     lock_domain(db,"attendance",a.employee_code)
#     a=db.scalar(select(Attendance).where(Attendance.id==aid).with_for_update())
#     if a.status!=AttendanceStatus.EN_COURS:fail(409,"ALREADY_FINISHED","Ce pointage est déjà terminé.")
#     exit_time=data.exitTime or utcnow()
#     if exit_time.tzinfo is None: exit_time=exit_time.replace(tzinfo=TZ)
#     if exit_time<a.entry_time or exit_time>utcnow():fail(400,"VALIDATION_ERROR","Heure de sortie invalide.")
#     mins=worked_minutes_between(a.entry_time,exit_time);d=a.entry_time.astimezone(TZ).date();amount=calculate_daily_salary(db,a.employee_code,d,mins);a.exit_time=exit_time;a.status=AttendanceStatus.TERMINEE;a.worked_minutes=mins;a.daily_salary=amount;a.exit_source=PunchSource.ADMIN
#     prev=int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==a.employee_code)) or 0);db.add(SalaryRecord(attendance_id=a.id,employee_code=a.employee_code,date=d,minutes=mins,amount=amount,cumulative_salary=prev+amount));audit(db,user,"ATTENDANCE_UPDATED",a.id,"Pointage arrêté à distance")
#     from .store import emit_after_commit, remove
#     remove(db,"attendance_tracking",str(a.id))
#     db.commit()
#     emit_after_commit(db,{"type":"attendance.updated"})
#     return {"workedMinutes":mins,"dailySalary":amount}
# @router.get('/me/salary')
# def my_salary(user:User=Depends(employee),db:Session=Depends(get_db)):
#     rows=db.scalars(select(SalaryRecord).where(SalaryRecord.employee_code==user.employee_code).order_by(SalaryRecord.created_at.desc())).all();bal=balance(db,user.employee_code);return {"records":[{"id":str(r.id),"employeeCode":r.employee_code,"attendanceId":str(r.attendance_id),"workDate":r.date.isoformat(),"workedMinutes":r.minutes,"dailySalary":r.amount,"cumulativeSalary":r.cumulative_salary,"createdAt":iso(r.created_at)} for r in rows],**bal,"totalMinutes":sum(r.minutes for r in rows)}
# @router.get('/salary/summary')
# def salary_summary(user:User=Depends(admin),db:Session=Depends(get_db)):
#     result=[]; totals={"earned":0,"paid":0,"due":0}
#     for e in db.scalars(select(Employee).order_by(Employee.last_name,Employee.first_name)):
#         b=balance(db,e.employee_code);result.append({"employee":employee_payload(e,db),**b});
#         for k in totals:totals[k]+=b[k]
#     return {"rows":result,"totals":totals}
# class TimesheetEntryIn(BaseModel):
#     hours:float=Field(ge=0,le=24)
#     note:str|None=Field(default=None,max_length=500)
# class TimesheetSaveIn(BaseModel): entries:list[TimesheetEntryIn]=Field(min_length=7,max_length=7)
# class TimesheetRejectIn(BaseModel): reason:str=Field(min_length=3,max_length=1000)
# def _timesheet_out(sheet, employee_row=None):
#     return {"id":str(sheet.id),"employeeCode":sheet.employee_code,"employeeName":f"{employee_row.first_name} {employee_row.last_name}" if employee_row else None,"weekStart":sheet.week_start.isoformat(),"entries":sheet.entries,"status":sheet.status,"submittedAt":iso(sheet.submitted_at),"approvedAt":iso(sheet.approved_at),"approvedBy":str(sheet.approved_by) if sheet.approved_by else None,"managerNote":sheet.manager_note,"totalHours":sum(float(e.get("hours",0)) for e in sheet.entries)}
# def _require_employee(db, code):
#     emp=db.get(Employee,code)
#     if not emp: fail(404,"NOT_FOUND","Salarié introuvable.")
#     return emp
# @router.get('/me/timesheets')
# def my_timesheets(user:User=Depends(employee),db:Session=Depends(get_db)):
#     _require_employee(db,user.employee_code)
#     sheets=db.scalars(select(Timesheet).where(Timesheet.employee_code==user.employee_code).order_by(Timesheet.week_start.desc()).limit(52)).all()
#     return [_timesheet_out(x) for x in sheets]
# @router.put('/me/timesheets/{week_start}')
# def save_my_timesheet(week_start:date,data:TimesheetSaveIn,user:User=Depends(employee),db:Session=Depends(get_db)):
#     _require_employee(db,user.employee_code)
#     if week_start.weekday()!=0: fail(400,"VALIDATION_ERROR","La semaine doit commencer un lundi.")
#     current_week = utcnow().astimezone(TZ).date() - timedelta(days=utcnow().astimezone(TZ).date().weekday())
#     if week_start < current_week: fail(409,"TIMESHEET_READ_ONLY","Les semaines passées sont disponibles uniquement en consultation.")
#     from .store import lock_domain
#     lock_domain(db,"timesheet",f"{user.employee_code}:{week_start.isoformat()}")
#     sheet=db.scalar(select(Timesheet).where(Timesheet.employee_code==user.employee_code,Timesheet.week_start==week_start).with_for_update())
#     if sheet and sheet.status not in {"DRAFT","RETURNED"}: fail(409,"TIMESHEET_LOCKED","Une feuille soumise ou approuvée ne peut plus être modifiée.")
#     entries=[{"hours":float(e.hours),"note":(e.note or "").strip()} for e in data.entries]
#     if not sheet: sheet=Timesheet(employee_code=user.employee_code,week_start=week_start,entries=entries,status="DRAFT");db.add(sheet)
#     else: sheet.entries=entries;sheet.status="DRAFT";sheet.manager_note=None
#     db.commit();db.refresh(sheet);return _timesheet_out(sheet)
# @router.post('/me/timesheets/{week_start}/submit')
# def submit_my_timesheet(week_start:date,user:User=Depends(employee),db:Session=Depends(get_db)):
#     _require_employee(db,user.employee_code)
#     sheet=db.scalar(select(Timesheet).where(Timesheet.employee_code==user.employee_code,Timesheet.week_start==week_start).with_for_update())
#     if not sheet: fail(404,"NOT_FOUND","Enregistrez d’abord votre feuille de temps.")
#     if sheet.status not in {"DRAFT","RETURNED"}: fail(409,"TIMESHEET_LOCKED","Cette feuille a déjà été soumise.")
#     if sum(float(e.get("hours",0)) for e in sheet.entries)<=0: fail(400,"VALIDATION_ERROR","Saisissez au moins une heure avant de soumettre.")
#     sheet.status="SUBMITTED";sheet.submitted_at=utcnow();sheet.manager_note=None;db.commit();db.refresh(sheet);return _timesheet_out(sheet)
# @router.get('/admin/timesheets')
# def list_timesheets(status:str="SUBMITTED",employeeCode:str|None=None,from_:date|None=Query(None,alias="from"),to_:date|None=Query(None,alias="to"),user:User=Depends(admin),db:Session=Depends(get_db)):
#     if status not in {"DRAFT","SUBMITTED","RETURNED","APPROVED","ALL"}: fail(400,"VALIDATION_ERROR","Filtre de statut invalide.")
#     stmt=select(Timesheet).order_by(Timesheet.week_start.desc(),Timesheet.submitted_at.asc())
#     if status!="ALL": stmt=stmt.where(Timesheet.status==status)
#     if employeeCode: stmt=stmt.where(Timesheet.employee_code==employeeCode)
#     if from_: stmt=stmt.where(Timesheet.week_start>=from_)
#     if to_: stmt=stmt.where(Timesheet.week_start<=to_)
#     result=[]
#     for sh in db.scalars(stmt.limit(500)):
#         result.append(_timesheet_out(sh,db.get(Employee,sh.employee_code)))
#     return result
# @router.post('/admin/timesheets/{sheet_id}/approve')
# def approve_timesheet(sheet_id:UUID,user:User=Depends(admin),db:Session=Depends(get_db)):
#     sheet=db.scalar(select(Timesheet).where(Timesheet.id==sheet_id).with_for_update())
#     if not sheet: fail(404,"NOT_FOUND","Timesheet introuvable.")
#     if sheet.status!="SUBMITTED": fail(409,"INVALID_TIMESHEET_STATE","Seules les feuilles soumises peuvent être validées.")
#     sheet.status="APPROVED";sheet.approved_at=utcnow();sheet.approved_by=user.id;sheet.manager_note=None
#     audit(db,user,"TIMESHEET_APPROVED",sheet.employee_code,f"Timesheet semaine {sheet.week_start.isoformat()} validée ({sum(float(e.get('hours',0)) for e in sheet.entries)} h)")
#     db.commit();db.refresh(sheet);return _timesheet_out(sheet,db.get(Employee,sheet.employee_code))
# @router.post('/admin/timesheets/{sheet_id}/return')
# def return_timesheet(sheet_id:UUID,data:TimesheetRejectIn,user:User=Depends(admin),db:Session=Depends(get_db)):
#     sheet=db.scalar(select(Timesheet).where(Timesheet.id==sheet_id).with_for_update())
#     if not sheet: fail(404,"NOT_FOUND","Timesheet introuvable.")
#     if sheet.status!="SUBMITTED": fail(409,"INVALID_TIMESHEET_STATE","Seules les feuilles soumises peuvent être renvoyées.")
#     sheet.status="RETURNED";sheet.manager_note=data.reason.strip()
#     audit(db,user,"TIMESHEET_RETURNED",sheet.employee_code,f"Timesheet semaine {sheet.week_start.isoformat()} renvoyée : {sheet.manager_note}")
#     db.commit();db.refresh(sheet);return _timesheet_out(sheet,db.get(Employee,sheet.employee_code))
# @router.get("/me/timesheets/prefill/{week_start}")
# def prefill_timesheet(week_start:date,user:User=Depends(employee),db:Session=Depends(get_db)):
#     _require_employee(db,user.employee_code)
#     if week_start.weekday()!=0: fail(400,"VALIDATION_ERROR","La semaine doit commencer un lundi.")
#     end=week_start+timedelta(days=7)
#     rows=db.scalars(select(Attendance).where(Attendance.employee_code==user.employee_code,Attendance.entry_time>=datetime.combine(week_start,time.min,tzinfo=TZ),Attendance.entry_time<datetime.combine(end,time.min,tzinfo=TZ)).order_by(Attendance.entry_time)).all()
#     suggested=[{"hours":0.0,"note":""} for _ in range(7)]
#     sources=[{"date":(week_start+timedelta(days=i)).isoformat(),"hours":0.0,"attendanceIds":[]} for i in range(7)]
#     for attendance in rows:
#         day=(attendance.entry_time.astimezone(TZ).date()-week_start).days
#         if 0<=day<7:
#             hours=round((attendance.worked_minutes or 0)/60,2)
#             suggested[day]["hours"]=round(suggested[day]["hours"]+hours,2)
#             sources[day]["hours"]=suggested[day]["hours"]
#             sources[day]["attendanceIds"].append(str(attendance.id))
#     sheet=db.scalar(select(Timesheet).where(Timesheet.employee_code==user.employee_code,Timesheet.week_start==week_start))
#     return {"weekStart":week_start.isoformat(),"entries":suggested,"sources":sources,"submittedEntries":sheet.entries if sheet else [],"differences":[]}
# @router.post("/admin/timesheets/{sheet_id}/unlock")
# def unlock_timesheet(sheet_id:UUID,data:dict=Body(...),user:User=Depends(admin),db:Session=Depends(get_db)):
#     sheet=db.scalar(select(Timesheet).where(Timesheet.id==sheet_id).with_for_update())
#     if not sheet: fail(404,"NOT_FOUND","Timesheet introuvable.")
#     reason=str(data.get("reason","")).strip()
#     if not reason: fail(400,"VALIDATION_ERROR","Le motif de déverrouillage est obligatoire.")
#     before={"status":sheet.status,"entries":sheet.entries}; sheet.status="RETURNED"; sheet.manager_note=reason
#     audit(db,user,"TIMESHEET_UNLOCKED",sheet.employee_code,f"Unlock reason={reason}; before={before}; after={{'status':'RETURNED','entries':{sheet.entries}}}")
#     db.commit();db.refresh(sheet);return _timesheet_out(sheet,db.get(Employee,sheet.employee_code))
# @router.post('/payments',status_code=201)
# def create_payment(data:PaymentIn,user:User=Depends(admin),db:Session=Depends(get_db)):
#     from .store import lock_domain
#     lock_domain(db,"salary",data.employeeCode)
#     e=db.get(Employee,data.employeeCode)
#     if not e:fail(404,"NOT_FOUND","Salarié introuvable.")
#     db.scalar(select(Employee.employee_code).where(Employee.employee_code==data.employeeCode).with_for_update())
#     if data.siteId and not db.get(Site,data.siteId): fail(404,"NOT_FOUND","Chantier introuvable.")
#     if data.status=="PAYE":
#         b=balance(db,data.employeeCode)
#         if data.amount>b['due']:fail(422,"AMOUNT_EXCEEDS_DUE","Le montant dépasse le reste à payer.",{"due":b['due']})
#     p=Payment(employee_code=data.employeeCode,amount=data.amount,note=data.note,payment_type=data.type,status=data.status,site_id=data.siteId,created_by=user.id);db.add(p);audit(db,user,"PAYMENT_CREATED",data.employeeCode,f"Paiement {data.amount} Ar; type={data.type}; statut={data.status}");db.commit();db.refresh(p);return payment_out(p,e)
# def payment_out(p,e):return {"id":str(p.id),"employeeCode":p.employee_code,"employeeName":f"{e.first_name} {e.last_name}" if e else p.employee_code,"amount":p.amount,"note":p.note or "","date":p.created_at.astimezone(TZ).date().isoformat(),"createdAt":iso(p.created_at),"type":p.payment_type,"status":p.status,"siteId":str(p.site_id) if p.site_id else None}
# @router.get('/payments')
# def payments(employeeCode:str|None=None,from_:date|None=Query(None,alias="from"),to_:date|None=Query(None,alias="to"),type_:str|None=Query(None,alias="type"),status:str|None=None,siteId:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
#     code=employeeCode
#     stmt=select(Payment).where(Payment.deleted_at.is_(None)).order_by(Payment.created_at.desc())
#     if code:stmt=stmt.where(Payment.employee_code==code)
#     if from_: stmt=stmt.where(func.date(Payment.created_at)>=from_)
#     if to_: stmt=stmt.where(func.date(Payment.created_at)<=to_)
#     if type_:stmt=stmt.where(Payment.payment_type==type_)
#     if status:
#         if status not in {"PAYE","EN_ATTENTE","ANNULE"}:fail(400,"VALIDATION_ERROR","Statut de paiement invalide.")
#         stmt=stmt.where(Payment.status==status)
#     if siteId:stmt=stmt.where(Payment.site_id==parse_uuid(siteId,"chantier"))
#     return [payment_out(p,db.get(Employee,p.employee_code)) for p in db.scalars(stmt)]
# @router.patch("/payments/{payment_id}")
# def edit_payment(payment_id:UUID,data:PaymentPatch,user:User=Depends(admin),db:Session=Depends(get_db)):
#     p=db.scalar(select(Payment).where(Payment.id==payment_id).with_for_update())
#     if not p or p.deleted_at is not None: fail(404,"NOT_FOUND","Paiement introuvable.")
#     fields=data.model_fields_set
#     before={"amount":p.amount,"note":p.note,"type":p.payment_type,"status":p.status,"siteId":str(p.site_id) if p.site_id else None}
#     amount=data.amount if "amount" in fields else p.amount
#     status=data.status if "status" in fields and data.status is not None else p.status
#     if status=="PAYE":
#         earned=int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==p.employee_code)) or 0)
#         paid_other=int(db.scalar(select(func.coalesce(func.sum(Payment.amount),0)).where(Payment.employee_code==p.employee_code,Payment.deleted_at.is_(None),Payment.status=="PAYE",Payment.id!=p.id)) or 0)
#         if amount>earned-paid_other:fail(422,"AMOUNT_EXCEEDS_DUE","Le montant dépasse le reste à payer.",{"due":max(0,earned-paid_other)})
#     if "amount" in fields:p.amount=amount
#     if "note" in fields:p.note=data.note
#     if "type" in fields and data.type is not None:p.payment_type=data.type.strip()
#     if "status" in fields and data.status is not None:p.status=data.status
#     if "siteId" in fields:
#         if data.siteId and not db.get(Site,data.siteId):fail(404,"NOT_FOUND","Chantier introuvable.")
#         p.site_id=data.siteId
#     after={"amount":p.amount,"note":p.note,"type":p.payment_type,"status":p.status,"siteId":str(p.site_id) if p.site_id else None}
#     audit(db,user,"PAYMENT_UPDATED",p.employee_code,f"Paiement {p.id}: avant={before}; après={after}")
#     db.commit();db.refresh(p);return payment_out(p,db.get(Employee,p.employee_code))
# @router.delete('/payments/{payment_id}',status_code=204)
# def soft_delete_payment(payment_id:str,data:dict=Body(...),user:User=Depends(admin),db:Session=Depends(get_db)):
#     from uuid import UUID
#     from .models import Payment
#     try: pid=UUID(payment_id)
#     except ValueError: fail(404,"NOT_FOUND","Paiement introuvable.")
#     payment=db.get(Payment,pid)
#     if not payment or payment.deleted_at is not None: fail(404,"NOT_FOUND","Paiement introuvable.")
#     reason=str(data.get("reason","")).strip()
#     if not reason: fail(400,"VALIDATION_ERROR","Le motif de suppression est obligatoire.")
#     payment.deleted_at=utcnow(); payment.deleted_by=user.id; payment.deletion_reason=reason
#     audit(db,user,"PAYMENT_SOFT_DELETED",payment.employee_code,f"Paiement {payment.amount} Ar supprimé (soft delete). Motif: {reason}")
#     db.commit()
# @router.get('/payments/deleted')
# def deleted_payments(employeeCode:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
#     stmt=select(Payment).where(Payment.deleted_at.is_not(None)).order_by(Payment.deleted_at.desc())
#     if employeeCode: stmt=stmt.where(Payment.employee_code==employeeCode)
#     result=[]
#     for payment in db.scalars(stmt):
#         item=payment_out(payment,db.get(Employee,payment.employee_code)); item.update(deletedAt=iso(payment.deleted_at),deletedBy=str(payment.deleted_by),deletionReason=payment.deletion_reason); result.append(item)
#     return result
# @router.get('/me/payments')
# def my_payments(user:User=Depends(employee),db:Session=Depends(get_db)):
#     stmt=select(Payment).where(Payment.employee_code==user.employee_code,Payment.deleted_at.is_(None)).order_by(Payment.created_at.desc())
#     return [payment_out(p,db.get(Employee,p.employee_code)) for p in db.scalars(stmt)]
# @router.get('/audit-logs')
# def audit_logs(action:str|None=None,from_:str|None=Query(None,alias='from'),to_:str|None=Query(None,alias='to'),limit:int=Query(200,ge=1,le=1000),user:User=Depends(admin),db:Session=Depends(get_db)):
#     from .models import AuditLog
#     stmt=select(AuditLog).order_by(AuditLog.created_at.desc()).limit(limit)
#     if action:stmt=stmt.where(AuditLog.action==action)
#     if from_:stmt=stmt.where(AuditLog.created_at>=datetime.fromisoformat(from_.replace('Z','+00:00')))
#     if to_:stmt=stmt.where(AuditLog.created_at<=datetime.fromisoformat(to_.replace('Z','+00:00')))
#     return [{"id":str(x.id),"createdAt":iso(x.created_at),"userLabel":x.user_label,"action":x.action,"targetId":x.target_id,"summary":x.summary} for x in db.scalars(stmt)]


# from datetime import datetime, date, time, timedelta, timezone
# from zoneinfo import ZoneInfo
# from math import radians,sin,cos,asin,sqrt
# from uuid import UUID
# from fastapi import Body, APIRouter, Depends, Query
# from fastapi.responses import Response
# from pydantic import BaseModel, Field, field_validator
# from sqlalchemy import select, func, and_, or_
# from sqlalchemy.orm import Session, selectinload
# from .core import get_db, current_user, admin, employee, fail, employee_payload, iso, audit, hash_password, settings, tenant_singleton
# from .models import User, Employee, Workplace, EmployeeWorkplace, Attendance, AttendanceStatus, PunchSource, SalaryRecord, Payment, AppSettings, Role, Timesheet, Site, utcnow
# router=APIRouter(tags=["application"])
# TZ=ZoneInfo(settings.timezone_name)

# def auto_close_attendance_tick(db: Session, now: datetime | None = None) -> bool:
#     """Clôture les pointages restés ouverts à 17 h, heure locale, du lundi au vendredi.

#     La clôture utilise l'heure planifiée (pas l'heure tardive de reprise du serveur),
#     ce qui évite de rémunérer par erreur la soirée ou le week-end après un oubli.
#     """
#     from .store import lock_domain, remove, emit_after_commit

#     current = (now or utcnow()).astimezone(timezone.utc)
#     lock_domain(db, "attendance-auto-close", "weekday-17")
#     opened = db.scalars(
#         select(Attendance).where(Attendance.status == AttendanceStatus.EN_COURS).with_for_update()
#     ).all()
#     changed = False
#     for attendance in opened:
#         local_entry = attendance.entry_time.astimezone(TZ)
#         # Une session n'est jamais clôturée avant son propre jour ouvré à 17 h.
#         cutoff_local = datetime.combine(local_entry.date(), time(17, 0), tzinfo=TZ)
#         if local_entry.weekday() >= 5 or local_entry >= cutoff_local:
#             continue
#         cutoff_utc = cutoff_local.astimezone(timezone.utc)
#         if current < cutoff_utc:
#             continue
#         minutes = worked_minutes_between(attendance.entry_time, cutoff_utc)
#         workday = local_entry.date()
#         amount = calculate_daily_salary(db, attendance.employee_code, workday, minutes)
#         attendance.exit_time = cutoff_utc
#         attendance.status = AttendanceStatus.TERMINEE
#         attendance.worked_minutes = minutes
#         attendance.daily_salary = amount
#         # Le modèle ne possède pas encore de source AUTO dédiée; EMPLOYEE conserve
#         # la compatibilité de l'énumération actuelle. La session est clôturée serveur.
#         attendance.exit_source = PunchSource.EMPLOYEE
#         cumulative = int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount), 0)).where(
#             SalaryRecord.employee_code == attendance.employee_code
#         )) or 0)
#         db.add(SalaryRecord(
#             attendance_id=attendance.id,
#             employee_code=attendance.employee_code,
#             date=workday,
#             minutes=minutes,
#             amount=amount,
#             cumulative_salary=cumulative + amount,
#         ))
#         remove(db, "attendance_tracking", str(attendance.id))
#         changed = True
#     if changed:
#         emit_after_commit(db, {"type": "attendance.updated"})
#     return changed
# class EmployeeCreate(BaseModel):
#     employeeCode:str|None=None; firstName:str; lastName:str; email:str|None=None; phone:str|None=None; position:str|None=""; hireDate:date|None=None; address:str|None=None; baseDailySalary:int=Field(default=0,ge=0); contractType:str="JOURNALIER"; monthlySalary:int|None=Field(default=None,gt=0); departmentIds:list[str]=Field(min_length=1); password:str=Field(min_length=6)
#     @field_validator("contractType")
#     @classmethod
#     def valid_contract(cls,v):
#         if v not in {"JOURNALIER","CDI"}: raise ValueError("contractType doit être JOURNALIER ou CDI")
#         return v
# class EmployeePatch(BaseModel): firstName:str|None=None; lastName:str|None=None; email:str|None=None; phone:str|None=None; position:str|None=None; hireDate:date|None=None; address:str|None=None; baseDailySalary:int|None=Field(default=None,ge=0); contractType:str|None=None; monthlySalary:int|None=Field(default=None,gt=0); departmentIds:list[str]|None=None
# class ActiveIn(BaseModel): active:bool
# class PasswordUpdate(BaseModel): newPassword:str=Field(min_length=6)
# class WorkplaceIn(BaseModel): name:str; latitude:float=Field(ge=-90,le=90); longitude:float=Field(ge=-180,le=180); radiusMeters:int=Field(default=100,ge=1,le=100000); geofencingEnabled:bool=True
# class WorkplacePatch(BaseModel): name:str|None=None; latitude:float|None=Field(default=None,ge=-90,le=90); longitude:float|None=Field(default=None,ge=-180,le=180); radiusMeters:int|None=Field(default=None,ge=1,le=100000); geofencingEnabled:bool|None=None
# class Location(BaseModel): latitude:float=Field(ge=-90,le=90); longitude:float=Field(ge=-180,le=180); altitude:float|None=None; accuracy:float=Field(default=0,ge=0); address:str|None=None
# class ClockIn(BaseModel): workplaceId:UUID; location:Location
# class ClockOut(BaseModel): location:Location
# class AdminClockIn(BaseModel): employeeCode:str=Field(min_length=1,max_length=30); workplaceId:UUID
# class AdminClockOut(BaseModel): exitTime:datetime|None=None
# class PaymentIn(BaseModel):
#     employeeCode:str
#     amount:int=Field(gt=0)
#     note:str|None=None
#     type:str=Field(default="SALAIRE",min_length=1,max_length=50)
#     status:str=Field(default="PAYE")
#     siteId:UUID|None=None
#     @field_validator("status")
#     @classmethod
#     def valid_payment_status(cls,v):
#         if v not in {"PAYE","EN_ATTENTE","ANNULE"}: raise ValueError("Statut de paiement invalide")
#         return v
# class PaymentPatch(BaseModel):
#     amount:int|None=Field(default=None,gt=0)
#     note:str|None=None
#     type:str|None=Field(default=None,min_length=1,max_length=50)
#     status:str|None=None
#     siteId:UUID|None=None
#     @field_validator("status")
#     @classmethod
#     def valid_patch_payment_status(cls,v):
#         if v is not None and v not in {"PAYE","EN_ATTENTE","ANNULE"}: raise ValueError("Statut de paiement invalide")
#         return v
# class SettingsIn(BaseModel): dailySalary:int|None=Field(default=None,ge=0); normalWorkMinutes:int|None=Field(default=None,gt=0,le=1440); toleranceMinutes:int|None=Field(default=None,ge=0); normalEntryTime:str|None=None; presenceCheckEnabled:bool|None=None; presenceCheckIntervalMinutes:int|None=Field(default=None,ge=15,le=720); companyName:str|None=None; companyAddress:str|None=None; companyPhone:str|None=None; companyEmail:str|None=None; companyNif:str|None=None; companyStat:str|None=None; defaultTaxRate:float|None=Field(default=None,ge=0,le=100); documentFooter:str|None=None

# def workplace_out(w): return {"id":str(w.id),"name":w.name,"latitude":float(w.latitude),"longitude":float(w.longitude),"radiusMeters":w.radius_meters,"geofencingEnabled":w.geofencing_enabled}
# def haversine(lat1,lon1,lat2,lon2):
#     r=6371000; a=radians(lat2-lat1); b=radians(lon2-lon1); h=sin(a/2)**2+cos(radians(lat1))*cos(radians(lat2))*sin(b/2)**2
#     return 2*r*asin(sqrt(h))
# def day_bounds(now=None):
#     here=(now or utcnow()).astimezone(TZ); start=datetime.combine(here.date(),time.min,TZ).astimezone(timezone.utc); return here.date(),start,start+timedelta(days=1)
# def worked_minutes_between(start: datetime, end: datetime) -> int:
#     """Minutes écoulées moins le chevauchement avec la pause fixe 12:00–13:00 locale."""
#     if start.tzinfo is None:
#         start = start.replace(tzinfo=timezone.utc)
#     if end.tzinfo is None:
#         end = end.replace(tzinfo=timezone.utc)
#     start_utc, end_utc = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
#     elapsed = max(0, (end_utc - start_utc).total_seconds())
#     cursor = start_utc.astimezone(TZ).date()
#     last_day = end_utc.astimezone(TZ).date()
#     lunch_seconds = 0
#     while cursor <= last_day:
#         if cursor.weekday() < 5:
#             lunch_start = datetime.combine(cursor, time(12, 0), tzinfo=TZ).astimezone(timezone.utc)
#             lunch_end = datetime.combine(cursor, time(13, 0), tzinfo=TZ).astimezone(timezone.utc)
#             lunch_seconds += max(0, (min(end_utc, lunch_end) - max(start_utc, lunch_start)).total_seconds())
#         cursor += timedelta(days=1)
#     return max(0, round((elapsed - lunch_seconds) / 60))

# def clamp_employee_exit_to_schedule(start: datetime, end: datetime) -> datetime:
#     """Pour une sortie tardive, ne jamais compter après 17 h le jour ouvré de l'entrée."""
#     local_start = start.astimezone(TZ)
#     local_end = end.astimezone(TZ)
#     cutoff = datetime.combine(local_start.date(), time(17, 0), tzinfo=TZ)
#     if local_start.weekday() < 5 and local_start < cutoff and local_end >= cutoff:
#         return cutoff.astimezone(timezone.utc)
#     return end
# def gps(w,loc):
#     distance=round(haversine(float(w.latitude),float(w.longitude),loc.latitude,loc.longitude),1); within=distance<=w.radius_meters
#     return {"employeeLatitude":loc.latitude,"employeeLongitude":loc.longitude,"departmentLatitude":float(w.latitude),"departmentLongitude":float(w.longitude),"withinRadius":within,"distance":distance,"radiusMeters":w.radius_meters}
# def att_out(a,db,with_names=False):
#     emp=db.get(Employee,a.employee_code); w=db.get(Workplace,a.workplace_id) if a.workplace_id else None
#     from .store import rows
#     site=next((x for x in rows(db,"sites") if x.get("id")==str(a.site_id)),None) if a.site_id else None
#     result={"id":str(a.id),"employeeCode":a.employee_code,"workDate":a.entry_time.astimezone(TZ).date().isoformat(),"workplaceId":str(a.workplace_id) if a.workplace_id else None,"departmentName":a.department_name,"siteId":str(a.site_id) if a.site_id else None,"status":a.status.value,"entryTime":iso(a.entry_time),"exitTime":iso(a.exit_time),"workedMinutes":a.worked_minutes,"dailySalary":a.daily_salary,"entrySource":a.entry_source.value,"exitSource":a.exit_source.value if a.exit_source else None,"entryLocation":a.entry_location,"exitLocation":a.exit_location,"entryGpsCheck":a.entry_gps_check,"exitGpsCheck":a.exit_gps_check}
#     if with_names:
#         result.update(employeeName=f"{emp.first_name} {emp.last_name}" if emp else "",siteName=site.get("name") if site else None)
#         cfg=tenant_singleton(db,AppSettings,1)
#         tolerance=int(cfg.tolerance_minutes if cfg else 10)
#         entry_time=(cfg.normal_entry_time if cfg else "08:00")
#         try:
#             hh,mm=map(int,entry_time.split(":")); scheduled=datetime.combine(a.entry_time.astimezone(TZ).date(),time(hh,mm),tzinfo=TZ)
#             result["isLate"]=(a.entry_time.astimezone(TZ)>scheduled+timedelta(minutes=tolerance))
#         except (ValueError,AttributeError): result["isLate"]=False
#     return result
# def balance(db,code):
#     earned=db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==code)) or 0
#     paid=db.scalar(select(func.coalesce(func.sum(Payment.amount),0)).where(Payment.employee_code==code,Payment.deleted_at.is_(None),Payment.status=="PAYE")) or 0
#     return {"earned":int(earned),"paid":int(paid),"due":int(earned-paid)}
# def ensure_employee_access(user,code):
#     if user.role==Role.employee and user.employee_code!=code: fail(403,"FORBIDDEN","Accès réservé à vos données.")

# def parse_uuid(value,label="identifiant"):
#     try:return UUID(str(value))
#     except (ValueError,TypeError,AttributeError):fail(400,"VALIDATION_ERROR",f"Le {label} est invalide.")

# def check_workplace(db,code,wid):
#     try: parsed=UUID(str(wid))
#     except (ValueError,TypeError,AttributeError): fail(400,"VALIDATION_ERROR","Identifiant du lieu invalide.")
#     w=db.get(Workplace,parsed)
#     if not w: fail(404,"NOT_FOUND","Lieu de travail introuvable.")
#     if not db.get(Employee,code) or not any(str(x.id)==str(w.id) for x in db.get(Employee,code).workplaces): fail(422,"DEPARTMENT_NOT_ALLOWED","Vous n'êtes pas autorisé à pointer sur ce lieu.")
#     return w

# def calculate_daily_salary(db,code,work_date,minutes):
#     e=db.get(Employee,code); st=work_date
#     prev=db.scalars(select(SalaryRecord.minutes).where(SalaryRecord.employee_code==code,SalaryRecord.date==st)).all(); all_minutes=sum(prev)+minutes
#     cfg=tenant_singleton(db,AppSettings,1); normal=cfg.normal_work_minutes if cfg else 480
#     from math import floor
#     total=floor(e.base_daily_salary*min(all_minutes,normal)/normal+0.5) if normal else 0
#     previously=sum(db.scalars(select(SalaryRecord.amount).where(SalaryRecord.employee_code==code,SalaryRecord.date==st)).all())
#     return max(0,total-previously)

# @router.get('/employees')
# def employees(active:bool|None=None,q:str|None=None,departmentId:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
#     stmt=select(Employee).options(selectinload(Employee.workplaces)).order_by(Employee.last_name,Employee.first_name)
#     if active is not None: stmt=stmt.where(Employee.active==active)
#     if q: stmt=stmt.where((Employee.first_name.ilike(f"%{q}%"))|(Employee.last_name.ilike(f"%{q}%"))|(Employee.employee_code.ilike(f"%{q}%")))
#     if departmentId: stmt=stmt.join(Employee.workplaces).where(Workplace.id==parse_uuid(departmentId,"lieu de travail"))
#     return [employee_payload(e,db) for e in db.scalars(stmt).unique()]
# @router.get('/employees/{code}')
# def get_employee(code:str,user:User=Depends(current_user),db:Session=Depends(get_db)):
#     ensure_employee_access(user,code); e=db.scalar(select(Employee).options(selectinload(Employee.workplaces)).where(Employee.employee_code==code))
#     if not e: fail(404,"NOT_FOUND","Salarié introuvable.")
#     return employee_payload(e,db)
# @router.get('/me/employee')
# def my_employee(user:User=Depends(employee),db:Session=Depends(get_db)): return get_employee(user.employee_code,user,db)
# @router.post('/employees',status_code=201)
# def create_employee(data:EmployeeCreate,user:User=Depends(admin),db:Session=Depends(get_db)):
#     seq=db.execute(__import__("sqlalchemy").text("SELECT nextval('employee_number_seq')")).scalar_one()
#     employee_number=f"ID-{seq:03d}"
#     # Nouveau formulaire: aucun code public n'est demandé. Les clients antérieurs
#     # peuvent encore transmettre un code de connexion existant sans le réécrire.
#     code=(data.employeeCode or "").strip() or employee_number
#     if len(code)>30: fail(400,"VALIDATION_ERROR","Le code de connexion est limité à 30 caractères.")
#     if not data.firstName.strip() or not data.lastName.strip(): fail(400,"VALIDATION_ERROR","Le prénom et le nom sont obligatoires.")
#     if db.scalar(select(Employee.employee_code).where(func.lower(Employee.employee_code)==code.lower())): fail(409,"EMPLOYEE_CODE_TAKEN","Cet identifiant est déjà utilisé par un autre salarié.")
#     ws=[]
#     for wid in data.departmentIds:
#         w=db.get(Workplace,parse_uuid(wid,"lieu de travail"))
#         if not w: fail(400,"VALIDATION_ERROR","Un lieu de travail est invalide.")
#         ws.append(w)
#     email=data.email.strip().lower() if data.email and data.email.strip() else None
#     if email and db.scalar(select(User.id).where(func.lower(User.email)==email)): fail(409,"EMAIL_TAKEN","Cette adresse e-mail est déjà utilisée.")
#     if data.contractType=="CDI" and not data.monthlySalary: fail(400,"VALIDATION_ERROR","Le salaire mensuel est obligatoire pour un contrat CDI.")
#     e=Employee(employee_code=code,employee_number=employee_number,first_name=data.firstName.strip(),last_name=data.lastName.strip(),email=email,phone=data.phone,position=data.position or "",hire_date=data.hireDate,address=data.address,base_daily_salary=data.baseDailySalary,contract_type=data.contractType,monthly_salary=data.monthlySalary,workplaces=ws)
#     db.add(e); db.flush(); db.add(User(role=Role.employee,employee_code=code,email=email,password_hash=hash_password(data.password))); audit(db,user,"EMPLOYEE_CREATED",code,f"Salarié {e.first_name} {e.last_name} ({code}) créé"); db.commit(); return employee_payload(e,db)
# @router.patch('/employees/{code}')
# def patch_employee(code:str,data:EmployeePatch,user:User=Depends(admin),db:Session=Depends(get_db)):
#     from .store import lock_domain
#     lock_domain(db,"employees",code)
#     e=db.get(Employee,code)
#     if not e: fail(404,"NOT_FOUND","Salarié introuvable.")
#     account=db.scalar(select(User).where(User.employee_code==code))
#     fields=data.model_fields_set
#     for field,key in [("firstName","first_name"),("lastName","last_name"),("email","email"),("phone","phone"),("position","position"),("hireDate","hire_date"),("address","address"),("baseDailySalary","base_daily_salary"),("contractType","contract_type"),("monthlySalary","monthly_salary")]:
#         if field in fields:
#             v=getattr(data,field)
#             if field in ("firstName","lastName") and (v is None or not v.strip()): fail(400,"VALIDATION_ERROR","Le prénom et le nom ne peuvent pas être vides.")
#             if field=="baseDailySalary" and v is None: fail(400,"VALIDATION_ERROR","Le salaire journalier ne peut pas être nul.")
#             if field=="email":
#                 email=v.strip().lower() if v and v.strip() else None
#                 if email and db.scalar(select(User.id).where(func.lower(User.email)==email,User.id!=account.id if account else True)): fail(409,"EMAIL_TAKEN","Cette adresse e-mail est déjà utilisée.")
#                 e.email=email
#                 if account: account.email=email
#             else: setattr(e,key,v.strip() if field in ("firstName","lastName") else (v or "" if field=="position" else v))
#     if "contractType" in fields and data.contractType not in {"JOURNALIER","CDI"}: fail(400,"VALIDATION_ERROR","Le type de contrat doit être JOURNALIER ou CDI.")
#     if e.contract_type=="CDI" and not e.monthly_salary: fail(400,"VALIDATION_ERROR","Le salaire mensuel est obligatoire pour un contrat CDI.")
#     if "departmentIds" in fields:
#         if data.departmentIds is None: fail(400,"VALIDATION_ERROR","Au moins un lieu de travail est requis.")
#         if not data.departmentIds: fail(400,"VALIDATION_ERROR","Au moins un lieu de travail est requis.")
#         selected=[db.get(Workplace,parse_uuid(i,"lieu de travail")) for i in data.departmentIds]
#         if any(w is None for w in selected): fail(400,"VALIDATION_ERROR","Un lieu de travail est invalide.")
#         e.workplaces=selected
#     audit(db,user,"EMPLOYEE_UPDATED",code,"Fiche salarié modifiée");db.commit();return employee_payload(e,db)
# @router.patch('/employees/{code}/active',status_code=204)
# def active_employee(code:str,data:ActiveIn,user:User=Depends(admin),db:Session=Depends(get_db)):
#     from .store import lock_domain
#     lock_domain(db,"employees",code)
#     e=db.get(Employee,code); u=db.scalar(select(User).where(User.employee_code==code))
#     if not e or not u:fail(404,"NOT_FOUND","Salarié introuvable.")
#     e.active=data.active;u.active=data.active;u.token_version+=1
#     if not data.active: db.execute(__import__('sqlalchemy').update(__import__('app.models',fromlist=['RefreshToken']).RefreshToken).where(__import__('app.models',fromlist=['RefreshToken']).RefreshToken.user_id==u.id).values(revoked_at=utcnow()))
#     audit(db,user,"EMPLOYEE_ENABLED" if data.active else "EMPLOYEE_DISABLED",code,"Statut du salarié modifié");uid=str(u.id);db.commit()
#     if not data.active:
#         from .store import emit_after_commit
#         emit_after_commit(db,{"type":"session.revoked"},{uid})
# @router.put('/employees/{code}/password',status_code=204)
# def employee_password(code:str,data:PasswordUpdate,user:User=Depends(admin),db:Session=Depends(get_db)):
#     from .store import lock_domain
#     lock_domain(db,"employees",code)
#     u=db.scalar(select(User).where(User.employee_code==code))
#     if not u:fail(404,"NOT_FOUND","Salarié introuvable.")
#     u.password_hash=hash_password(data.newPassword);u.token_version+=1
#     from .models import RefreshToken
#     db.execute(__import__('sqlalchemy').update(RefreshToken).where(RefreshToken.user_id==u.id).values(revoked_at=utcnow()))
#     audit(db,user,"EMPLOYEE_PASSWORD_CHANGED",code,"Mot de passe de salarié modifié");uid=str(u.id);db.commit()
#     from .store import emit_after_commit
#     emit_after_commit(db,{"type":"session.revoked"},{uid})
# @router.delete('/employees/{code}',status_code=204)
# def delete_employee(code:str,user:User=Depends(admin),db:Session=Depends(get_db)):
#     from .store import lock_domain
#     lock_domain(db,"employees",code)
#     e=db.get(Employee,code)
#     if not e:fail(404,"NOT_FOUND","Salarié introuvable.")
#     if db.scalar(select(Attendance.id).where(Attendance.employee_code==code).limit(1)) or db.scalar(select(Payment.id).where(Payment.employee_code==code).limit(1)):fail(409,"HAS_HISTORY","Ce salarié possède un historique. Désactivez-le plutôt.")
#     u=db.scalar(select(User).where(User.employee_code==code))
#     if u:
#         from .store import rows,save,remove
#         uid=str(u.id)
#         for chat in rows(db,"chats"):
#             if chat.get("directUserId")==uid:
#                 chat_id=str(chat.get("id"))
#                 for m in rows(db,"messages"):
#                     if m.get("chatId")==chat_id: remove(db,"messages",str(m.get("id")))
#                 for r in rows(db,"reads"):
#                     if r.get("chatId")==chat_id: remove(db,"reads",f"{chat_id}:{r.get('userId')}")
#                 remove(db,"chats",chat_id)
#             elif uid in chat.get("memberIds",[]):
#                 chat["memberIds"]=[x for x in chat.get("memberIds",[]) if x!=uid];save(db,"chats",chat,str(chat["id"]))
#         for domain in ("site_members","leaves","attendance_tracking"):
#             for item in rows(db,domain):
#                 if item.get("employeeCode")==code or (domain=="attendance_tracking" and item.get("employeeCode")==code):remove(db,domain,str(item.get("id") or item.get("attendanceId")))
#     else: uid=None
#     audit(db,user,"EMPLOYEE_DELETED",code,f"Salarié {e.first_name} {e.last_name} ({code}) supprimé");db.delete(e);db.commit()
#     if uid:
#         from .store import emit_after_commit
#         emit_after_commit(db,{"type":"session.revoked"},{uid})
# @router.get('/employees/{code}/balance')
# def employee_balance(code:str,user:User=Depends(current_user),db:Session=Depends(get_db)):ensure_employee_access(user,code);return balance(db,code)
# @router.get('/me/balance')
# def my_balance(user:User=Depends(employee),db:Session=Depends(get_db)):return balance(db,user.employee_code)

# @router.get('/workplaces')
# def workplaces(user:User=Depends(current_user),db:Session=Depends(get_db)):
#     stmt=select(Workplace).order_by(Workplace.name)
#     if user.role==Role.employee:
#         employee_row=db.get(Employee,user.employee_code)
#         if not employee_row:return []
#         return [workplace_out(w) for w in employee_row.workplaces]
#     return [workplace_out(w) for w in db.scalars(stmt)]
# @router.post('/workplaces',status_code=201)
# def create_workplace(data:WorkplaceIn,user:User=Depends(admin),db:Session=Depends(get_db)):
#     w=Workplace(name=data.name,latitude=data.latitude,longitude=data.longitude,radius_meters=data.radiusMeters,geofencing_enabled=data.geofencingEnabled);db.add(w);db.flush();audit(db,user,"WORKPLACE_CREATED",w.id,w.name);db.commit();return workplace_out(w)
# @router.patch('/workplaces/{wid}')
# def update_workplace(wid:str,data:WorkplacePatch,user:User=Depends(admin),db:Session=Depends(get_db)):
#     from .store import lock_domain
#     lock_domain(db,"workplaces",wid)
#     w=db.get(Workplace,parse_uuid(wid,"lieu de travail"));
#     if not w:fail(404,"NOT_FOUND","Lieu de travail introuvable.")
#     for src,dst in [("name","name"),("latitude","latitude"),("longitude","longitude"),("radiusMeters","radius_meters"),("geofencingEnabled","geofencing_enabled")]:
#         if src in data.model_fields_set:
#             value=getattr(data,src)
#             if value is None: fail(400,"VALIDATION_ERROR",f"Le champ {src} ne peut pas être nul.")
#             if src=="name" and not value.strip(): fail(400,"VALIDATION_ERROR","Le nom du lieu est obligatoire.")
#             setattr(w,dst,value.strip() if src=="name" else value)
#     audit(db,user,"WORKPLACE_UPDATED",w.id,w.name);db.commit();return workplace_out(w)
# @router.delete('/workplaces/{wid}',status_code=204)
# def delete_workplace(wid:str,user:User=Depends(admin),db:Session=Depends(get_db)):
#     from .store import lock_domain,rows,save
#     lock_domain(db,"workplaces",wid)
#     w=db.get(Workplace,parse_uuid(wid,"lieu de travail"));
#     if not w:fail(404,"NOT_FOUND","Lieu de travail introuvable.")
#     for site in rows(db,"sites"):
#         if site.get("workplaceId")==str(w.id): site["workplaceId"]=None;save(db,"sites",site,str(site["id"]))
#     audit(db,user,"WORKPLACE_DELETED",w.id,w.name);db.delete(w);db.commit()
# @router.get('/settings')
# def get_settings(user:User=Depends(current_user),db:Session=Depends(get_db)):
#     s=tenant_singleton(db,AppSettings,1)
#     if not s:return {"dailySalary":20000,"normalWorkMinutes":480,"toleranceMinutes":10,"normalEntryTime":"08:00","presenceCheckEnabled":True,"presenceCheckIntervalMinutes":60,"companyName":"","companyAddress":"","companyPhone":"","companyEmail":"","companyNif":"","companyStat":"","defaultTaxRate":0,"documentFooter":""}
#     return settings_out(s)
# def settings_out(s):return {"dailySalary":s.daily_salary,"normalWorkMinutes":s.normal_work_minutes,"toleranceMinutes":s.tolerance_minutes,"normalEntryTime":s.normal_entry_time,"presenceCheckEnabled":s.presence_check_enabled,"presenceCheckIntervalMinutes":s.presence_check_interval_minutes,"companyName":s.company_name or "","companyAddress":s.company_address or "","companyPhone":s.company_phone or "","companyEmail":s.company_email or "","companyNif":s.company_nif or "","companyStat":s.company_stat or "","defaultTaxRate":float(s.default_tax_rate or 0),"documentFooter":s.document_footer or ""}
# @router.put('/settings')
# def put_settings(data:SettingsIn,user:User=Depends(admin),db:Session=Depends(get_db)):
#     s=tenant_singleton(db,AppSettings,1) or AppSettings(id=1);db.add(s)
#     for a,b in [("dailySalary","daily_salary"),("normalWorkMinutes","normal_work_minutes"),("toleranceMinutes","tolerance_minutes"),("normalEntryTime","normal_entry_time"),("presenceCheckEnabled","presence_check_enabled"),("presenceCheckIntervalMinutes","presence_check_interval_minutes"),("companyName","company_name"),("companyAddress","company_address"),("companyPhone","company_phone"),("companyEmail","company_email"),("companyNif","company_nif"),("companyStat","company_stat"),("defaultTaxRate","default_tax_rate"),("documentFooter","document_footer")]:
#         if a in data.model_fields_set:
#             value=getattr(data,a)
#             if value is None and not (a.startswith("company") or a=="documentFooter"):
#                 fail(400,"VALIDATION_ERROR",f"Le champ {a} ne peut pas être nul.")
#             if a=="normalEntryTime" and value is not None:
#                 try: datetime.strptime(value,"%H:%M")
#                 except ValueError: fail(400,"VALIDATION_ERROR","Heure d'entrée invalide (HH:mm).")
#             if a.startswith("company") or a=="documentFooter": value=value or ""
#             setattr(s,b,value)
#     audit(db,user,"SETTINGS_UPDATED",1,"Paramètres modifiés");db.commit();return settings_out(s)

# @router.post('/attendance/clock-in')
# def clock_in(data:ClockIn,user:User=Depends(employee),db:Session=Depends(get_db)):
#     code=user.employee_code
#     emp=db.get(Employee,code)
#     if emp and emp.contract_type=="CDI": fail(403,"CONTRACT_USES_TIMESHEET","Le contrat CDI utilise le Timesheet hebdomadaire, pas le pointage direct.")
#     from .store import lock_domain
#     lock_domain(db,"attendance",code)
#     if db.scalar(select(Attendance.id).where(Attendance.employee_code==code,Attendance.status==AttendanceStatus.EN_COURS)):fail(409,"ALREADY_CLOCKED_IN","Vous avez déjà un pointage en cours.")
#     w=check_workplace(db,code,data.workplaceId);check=gps(w,data.location)
#     if w.geofencing_enabled and not check['withinRadius']:fail(422,"GPS_OUT_OF_RANGE","Pointage refusé — vous êtes en dehors du rayon autorisé.",{"distance":check['distance'],"radiusMeters":w.radius_meters})
#     at=Attendance(employee_code=code,workplace_id=w.id,department_name=w.name,status=AttendanceStatus.EN_COURS,entry_time=utcnow(),entry_source=PunchSource.EMPLOYEE,entry_location=data.location.model_dump(),entry_gps_check=check)
#     from .sites_api import _effective_site_id
#     site_id=_effective_site_id(db,w.id,at.entry_time,None)
#     if site_id:
#         try: at.site_id=UUID(site_id)
#         except (ValueError,TypeError): pass
#     db.add(at);db.commit();db.refresh(at)
#     from .store import emit_after_commit
#     emit_after_commit(db,{"type":"attendance.updated"})
#     return {"attendance":att_out(at,db),"gpsCheck":check}
# @router.post('/attendance/clock-out')
# def clock_out(data:ClockOut,user:User=Depends(employee),db:Session=Depends(get_db)):
#     from .store import lock_domain
#     lock_domain(db,"attendance",user.employee_code)
#     at=db.scalar(select(Attendance).where(Attendance.employee_code==user.employee_code,Attendance.status==AttendanceStatus.EN_COURS).with_for_update())
#     if not at:fail(409,"NO_OPEN_SESSION","Aucun pointage en cours.")
#     w=db.get(Workplace,at.workplace_id) if at.workplace_id else None; check=gps(w,data.location) if w else {"withinRadius":True,"distance":0,"radiusMeters":0,"location":data.location.model_dump()}
#     now=clamp_employee_exit_to_schedule(at.entry_time,utcnow());mins=worked_minutes_between(at.entry_time,now);workday=at.entry_time.astimezone(TZ).date();amount=calculate_daily_salary(db,user.employee_code,workday,mins)
#     at.exit_time=now;at.status=AttendanceStatus.TERMINEE;at.worked_minutes=mins;at.daily_salary=amount;at.exit_source=PunchSource.EMPLOYEE;at.exit_location=data.location.model_dump();at.exit_gps_check=check
#     prev=int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==user.employee_code)) or 0);db.add(SalaryRecord(attendance_id=at.id,employee_code=user.employee_code,date=workday,minutes=mins,amount=amount,cumulative_salary=prev+amount))
#     from .store import emit_after_commit, remove
#     remove(db,"attendance_tracking",str(at.id))
#     db.commit()
#     emit_after_commit(db,{"type":"attendance.updated"})
#     return {"workedMinutes":mins,"dailySalary":amount,"gpsCheck":check}
# @router.get('/me/attendance/today')
# def today_att(user:User=Depends(employee),db:Session=Depends(get_db)):
#     d,start,end=day_bounds()
#     rows=db.scalars(select(Attendance).where(
#         Attendance.employee_code==user.employee_code,
#         or_(and_(Attendance.entry_time>=start,Attendance.entry_time<end), Attendance.status==AttendanceStatus.EN_COURS)
#     ).order_by(Attendance.entry_time)).all()
#     return [att_out(a,db) for a in rows]
# @router.get('/me/attendance')
# def my_att(limit:int=Query(60,ge=1,le=300),user:User=Depends(employee),db:Session=Depends(get_db)):
#     rows=db.scalars(select(Attendance).where(Attendance.employee_code==user.employee_code).order_by(Attendance.entry_time.desc()).limit(limit)).all();return [att_out(a,db) for a in rows]
# def _attendance_stmt(date_:str|None,from_:str|None,to_:str|None,employeeCode:str|None,siteId:str|None,status:str|None):
#     stmt=select(Attendance)
#     def valid_day(v,label):
#         try:return date.fromisoformat(v)
#         except (ValueError,TypeError):fail(400,"VALIDATION_ERROR",f"La date {label} est invalide.")
#     if date_ and (from_ or to_): fail(400,"VALIDATION_ERROR","Utilisez date ou from/to, pas les deux.")
#     if date_:
#         target=valid_day(date_,"date"); ds=datetime.combine(target,time.min,TZ).astimezone(timezone.utc); de=datetime.combine(target+timedelta(days=1),time.min,TZ).astimezone(timezone.utc);stmt=stmt.where(Attendance.entry_time>=ds,Attendance.entry_time<de)
#     if from_:
#         target=valid_day(from_,"from"); ds=datetime.combine(target,time.min,TZ).astimezone(timezone.utc);stmt=stmt.where(Attendance.entry_time>=ds)
#     if to_:
#         target=valid_day(to_,"to"); de=datetime.combine(target+timedelta(days=1),time.min,TZ).astimezone(timezone.utc);stmt=stmt.where(Attendance.entry_time<de)
#     if from_ and to_ and valid_day(from_,"from")>valid_day(to_,"to"): fail(400,"VALIDATION_ERROR","La date from doit précéder to.")
#     if employeeCode: stmt=stmt.where(Attendance.employee_code==employeeCode)
#     if siteId: stmt=stmt.where(Attendance.site_id==parse_uuid(siteId,"chantier"))
#     if status:
#         status=status.upper()
#         if status not in {x.value for x in AttendanceStatus}: fail(400,"VALIDATION_ERROR","Statut de présence invalide.")
#         stmt=stmt.where(Attendance.status==AttendanceStatus(status))
#     return stmt

# @router.get('/attendance')
# def list_att(date_:str|None=Query(None,alias='date'),from_:str|None=Query(None,alias='from'),to_:str|None=Query(None,alias='to'),employeeCode:str|None=None,siteId:str|None=None,status:str|None=None,limit:int=Query(500,ge=1,le=1000),user:User=Depends(admin),db:Session=Depends(get_db)):
#     stmt=_attendance_stmt(date_,from_,to_,employeeCode,siteId,status).order_by(Attendance.entry_time.asc()).limit(limit)
#     return [att_out(a,db,True) for a in db.scalars(stmt)]

# @router.get('/attendance/totals')
# def attendance_totals(date_:str|None=Query(None,alias='date'),from_:str|None=Query(None,alias='from'),to_:str|None=Query(None,alias='to'),employeeCode:str|None=None,siteId:str|None=None,status:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
#     stmt=_attendance_stmt(date_,from_,to_,employeeCode,siteId,status)
#     rows=db.scalars(stmt.order_by(Attendance.entry_time)).all(); grouped={}
#     for a in rows:
#         key=(a.employee_code,a.entry_time.astimezone(TZ).date().isoformat())
#         if key not in grouped:
#             emp=db.get(Employee,a.employee_code); grouped[key]={"employeeCode":a.employee_code,"employeeName":f"{emp.first_name} {emp.last_name}" if emp else a.employee_code,"date":key[1],"totalMinutes":0}
#         grouped[key]["totalMinutes"]+=int(a.worked_minutes or 0)
#     result=list(grouped.values())
#     for x in result:x["totalHours"]=round(x["totalMinutes"]/60,2)
#     return result
# @router.post('/admin/attendance/clock-in')
# def admin_clock_in(data:AdminClockIn,user:User=Depends(admin),db:Session=Depends(get_db)):
#     code=data.employeeCode.strip(); emp=db.get(Employee,code)
#     if not emp:fail(404,"NOT_FOUND","Salarié introuvable.")
#     if emp.contract_type=="CDI": fail(403,"CONTRACT_USES_TIMESHEET","Le contrat CDI utilise le Timesheet hebdomadaire, pas le pointage direct.")
#     if not emp.active:fail(422,"ACCOUNT_DISABLED","Ce salarié est désactivé.")
#     from .store import lock_domain
#     lock_domain(db,"attendance",code)
#     w=db.get(Workplace,data.workplaceId)
#     if not w:fail(404,"NOT_FOUND","Lieu de travail introuvable.")
#     if db.scalar(select(Attendance.id).where(Attendance.employee_code==code,Attendance.status==AttendanceStatus.EN_COURS)):fail(409,"ALREADY_CLOCKED_IN","Ce salarié a déjà un pointage en cours.")
#     a=Attendance(employee_code=code,workplace_id=w.id,department_name=w.name,entry_time=utcnow(),entry_source=PunchSource.ADMIN)
#     from .store import emit_after_commit
#     from .sites_api import _effective_site_id
#     site_id=_effective_site_id(db,w.id,a.entry_time,None)
#     if site_id:
#         try:a.site_id=UUID(site_id)
#         except (ValueError,TypeError):pass
#     db.add(a);db.flush();audit(db,user,"ATTENDANCE_CREATED",a.id,f"Pointage démarré à distance pour {emp.first_name} {emp.last_name} ({w.name})");attendance_id=str(a.id);db.commit();emit_after_commit(db,{"type":"attendance.updated"});return {"id":attendance_id}
# @router.post('/admin/attendance/{aid}/clock-out')
# def admin_clock_out(aid:UUID,data:AdminClockOut,user:User=Depends(admin),db:Session=Depends(get_db)):
#     a=db.get(Attendance,aid);
#     if not a:fail(404,"NOT_FOUND","Pointage introuvable.")
#     from .store import lock_domain
#     lock_domain(db,"attendance",a.employee_code)
#     a=db.scalar(select(Attendance).where(Attendance.id==aid).with_for_update())
#     if a.status!=AttendanceStatus.EN_COURS:fail(409,"ALREADY_FINISHED","Ce pointage est déjà terminé.")
#     exit_time=data.exitTime or utcnow()
#     if exit_time.tzinfo is None: exit_time=exit_time.replace(tzinfo=TZ)
#     if exit_time<a.entry_time or exit_time>utcnow():fail(400,"VALIDATION_ERROR","Heure de sortie invalide.")
#     mins=worked_minutes_between(a.entry_time,exit_time);d=a.entry_time.astimezone(TZ).date();amount=calculate_daily_salary(db,a.employee_code,d,mins);a.exit_time=exit_time;a.status=AttendanceStatus.TERMINEE;a.worked_minutes=mins;a.daily_salary=amount;a.exit_source=PunchSource.ADMIN
#     prev=int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==a.employee_code)) or 0);db.add(SalaryRecord(attendance_id=a.id,employee_code=a.employee_code,date=d,minutes=mins,amount=amount,cumulative_salary=prev+amount));audit(db,user,"ATTENDANCE_UPDATED",a.id,"Pointage arrêté à distance")
#     from .store import emit_after_commit, remove
#     remove(db,"attendance_tracking",str(a.id))
#     db.commit()
#     emit_after_commit(db,{"type":"attendance.updated"})
#     return {"workedMinutes":mins,"dailySalary":amount}
# @router.get('/me/salary')
# def my_salary(user:User=Depends(employee),db:Session=Depends(get_db)):
#     rows=db.scalars(select(SalaryRecord).where(SalaryRecord.employee_code==user.employee_code).order_by(SalaryRecord.created_at.desc())).all();bal=balance(db,user.employee_code);return {"records":[{"id":str(r.id),"employeeCode":r.employee_code,"attendanceId":str(r.attendance_id),"workDate":r.date.isoformat(),"workedMinutes":r.minutes,"dailySalary":r.amount,"cumulativeSalary":r.cumulative_salary,"createdAt":iso(r.created_at)} for r in rows],**bal,"totalMinutes":sum(r.minutes for r in rows)}
# @router.get('/salary/summary')
# def salary_summary(user:User=Depends(admin),db:Session=Depends(get_db)):
#     result=[]; totals={"earned":0,"paid":0,"due":0}
#     for e in db.scalars(select(Employee).order_by(Employee.last_name,Employee.first_name)):
#         b=balance(db,e.employee_code);result.append({"employee":employee_payload(e,db),**b});
#         for k in totals:totals[k]+=b[k]
#     return {"rows":result,"totals":totals}
# class TimesheetEntryIn(BaseModel):
#     hours:float=Field(ge=0,le=24)
#     note:str|None=Field(default=None,max_length=500)
# class TimesheetSaveIn(BaseModel): entries:list[TimesheetEntryIn]=Field(min_length=7,max_length=7)
# class TimesheetRejectIn(BaseModel): reason:str=Field(min_length=3,max_length=1000)
# def _timesheet_out(sheet, employee_row=None):
#     return {"id":str(sheet.id),"employeeCode":sheet.employee_code,"employeeName":f"{employee_row.first_name} {employee_row.last_name}" if employee_row else None,"weekStart":sheet.week_start.isoformat(),"entries":sheet.entries,"status":sheet.status,"submittedAt":iso(sheet.submitted_at),"approvedAt":iso(sheet.approved_at),"approvedBy":str(sheet.approved_by) if sheet.approved_by else None,"managerNote":sheet.manager_note,"totalHours":sum(float(e.get("hours",0)) for e in sheet.entries)}
# def _require_employee(db, code):
#     emp=db.get(Employee,code)
#     if not emp: fail(404,"NOT_FOUND","Salarié introuvable.")
#     return emp
# @router.get('/me/timesheets')
# def my_timesheets(user:User=Depends(employee),db:Session=Depends(get_db)):
#     _require_employee(db,user.employee_code)
#     sheets=db.scalars(select(Timesheet).where(Timesheet.employee_code==user.employee_code).order_by(Timesheet.week_start.desc()).limit(52)).all()
#     return [_timesheet_out(x) for x in sheets]
# @router.put('/me/timesheets/{week_start}')
# def save_my_timesheet(week_start:date,data:TimesheetSaveIn,user:User=Depends(employee),db:Session=Depends(get_db)):
#     _require_employee(db,user.employee_code)
#     if week_start.weekday()!=0: fail(400,"VALIDATION_ERROR","La semaine doit commencer un lundi.")
#     from .store import lock_domain
#     lock_domain(db,"timesheet",f"{user.employee_code}:{week_start.isoformat()}")
#     sheet=db.scalar(select(Timesheet).where(Timesheet.employee_code==user.employee_code,Timesheet.week_start==week_start).with_for_update())
#     if sheet and sheet.status not in {"DRAFT","RETURNED"}: fail(409,"TIMESHEET_LOCKED","Une feuille soumise ou approuvée ne peut plus être modifiée.")
#     entries=[{"hours":float(e.hours),"note":(e.note or "").strip()} for e in data.entries]
#     if not sheet: sheet=Timesheet(employee_code=user.employee_code,week_start=week_start,entries=entries,status="DRAFT");db.add(sheet)
#     else: sheet.entries=entries;sheet.status="DRAFT";sheet.manager_note=None
#     db.commit();db.refresh(sheet);return _timesheet_out(sheet)
# @router.post('/me/timesheets/{week_start}/submit')
# def submit_my_timesheet(week_start:date,user:User=Depends(employee),db:Session=Depends(get_db)):
#     _require_employee(db,user.employee_code)
#     sheet=db.scalar(select(Timesheet).where(Timesheet.employee_code==user.employee_code,Timesheet.week_start==week_start).with_for_update())
#     if not sheet: fail(404,"NOT_FOUND","Enregistrez d’abord votre feuille de temps.")
#     if sheet.status not in {"DRAFT","RETURNED"}: fail(409,"TIMESHEET_LOCKED","Cette feuille a déjà été soumise.")
#     if sum(float(e.get("hours",0)) for e in sheet.entries)<=0: fail(400,"VALIDATION_ERROR","Saisissez au moins une heure avant de soumettre.")
#     sheet.status="SUBMITTED";sheet.submitted_at=utcnow();sheet.manager_note=None;db.commit();db.refresh(sheet);return _timesheet_out(sheet)
# @router.get('/admin/timesheets')
# def list_timesheets(status:str="SUBMITTED",employeeCode:str|None=None,from_:date|None=Query(None,alias="from"),to_:date|None=Query(None,alias="to"),user:User=Depends(admin),db:Session=Depends(get_db)):
#     if status not in {"DRAFT","SUBMITTED","RETURNED","APPROVED","ALL"}: fail(400,"VALIDATION_ERROR","Filtre de statut invalide.")
#     stmt=select(Timesheet).order_by(Timesheet.week_start.desc(),Timesheet.submitted_at.asc())
#     if status!="ALL": stmt=stmt.where(Timesheet.status==status)
#     if employeeCode: stmt=stmt.where(Timesheet.employee_code==employeeCode)
#     if from_: stmt=stmt.where(Timesheet.week_start>=from_)
#     if to_: stmt=stmt.where(Timesheet.week_start<=to_)
#     result=[]
#     for sh in db.scalars(stmt.limit(500)):
#         result.append(_timesheet_out(sh,db.get(Employee,sh.employee_code)))
#     return result
# @router.post('/admin/timesheets/{sheet_id}/approve')
# def approve_timesheet(sheet_id:UUID,user:User=Depends(admin),db:Session=Depends(get_db)):
#     sheet=db.scalar(select(Timesheet).where(Timesheet.id==sheet_id).with_for_update())
#     if not sheet: fail(404,"NOT_FOUND","Timesheet introuvable.")
#     if sheet.status!="SUBMITTED": fail(409,"INVALID_TIMESHEET_STATE","Seules les feuilles soumises peuvent être validées.")
#     sheet.status="APPROVED";sheet.approved_at=utcnow();sheet.approved_by=user.id;sheet.manager_note=None
#     audit(db,user,"TIMESHEET_APPROVED",sheet.employee_code,f"Timesheet semaine {sheet.week_start.isoformat()} validée ({sum(float(e.get('hours',0)) for e in sheet.entries)} h)")
#     db.commit();db.refresh(sheet);return _timesheet_out(sheet,db.get(Employee,sheet.employee_code))
# @router.post('/admin/timesheets/{sheet_id}/return')
# def return_timesheet(sheet_id:UUID,data:TimesheetRejectIn,user:User=Depends(admin),db:Session=Depends(get_db)):
#     sheet=db.scalar(select(Timesheet).where(Timesheet.id==sheet_id).with_for_update())
#     if not sheet: fail(404,"NOT_FOUND","Timesheet introuvable.")
#     if sheet.status!="SUBMITTED": fail(409,"INVALID_TIMESHEET_STATE","Seules les feuilles soumises peuvent être renvoyées.")
#     sheet.status="RETURNED";sheet.manager_note=data.reason.strip()
#     audit(db,user,"TIMESHEET_RETURNED",sheet.employee_code,f"Timesheet semaine {sheet.week_start.isoformat()} renvoyée : {sheet.manager_note}")
#     db.commit();db.refresh(sheet);return _timesheet_out(sheet,db.get(Employee,sheet.employee_code))
# @router.get("/me/timesheets/prefill/{week_start}")
# def prefill_timesheet(week_start:date,user:User=Depends(employee),db:Session=Depends(get_db)):
#     _require_employee(db,user.employee_code)
#     if week_start.weekday()!=0: fail(400,"VALIDATION_ERROR","La semaine doit commencer un lundi.")
#     end=week_start+timedelta(days=7)
#     rows=db.scalars(select(Attendance).where(Attendance.employee_code==user.employee_code,Attendance.entry_time>=datetime.combine(week_start,time.min,tzinfo=TZ),Attendance.entry_time<datetime.combine(end,time.min,tzinfo=TZ)).order_by(Attendance.entry_time)).all()
#     suggested=[{"hours":0.0,"note":""} for _ in range(7)]
#     sources=[{"date":(week_start+timedelta(days=i)).isoformat(),"hours":0.0,"attendanceIds":[]} for i in range(7)]
#     for attendance in rows:
#         day=(attendance.entry_time.astimezone(TZ).date()-week_start).days
#         if 0<=day<7:
#             hours=round((attendance.worked_minutes or 0)/60,2)
#             suggested[day]["hours"]=round(suggested[day]["hours"]+hours,2)
#             sources[day]["hours"]=suggested[day]["hours"]
#             sources[day]["attendanceIds"].append(str(attendance.id))
#     sheet=db.scalar(select(Timesheet).where(Timesheet.employee_code==user.employee_code,Timesheet.week_start==week_start))
#     return {"weekStart":week_start.isoformat(),"entries":suggested,"sources":sources,"submittedEntries":sheet.entries if sheet else [],"differences":[]}
# @router.post("/admin/timesheets/{sheet_id}/unlock")
# def unlock_timesheet(sheet_id:UUID,data:dict=Body(...),user:User=Depends(admin),db:Session=Depends(get_db)):
#     sheet=db.scalar(select(Timesheet).where(Timesheet.id==sheet_id).with_for_update())
#     if not sheet: fail(404,"NOT_FOUND","Timesheet introuvable.")
#     reason=str(data.get("reason","")).strip()
#     if not reason: fail(400,"VALIDATION_ERROR","Le motif de déverrouillage est obligatoire.")
#     before={"status":sheet.status,"entries":sheet.entries}; sheet.status="RETURNED"; sheet.manager_note=reason
#     audit(db,user,"TIMESHEET_UNLOCKED",sheet.employee_code,f"Unlock reason={reason}; before={before}; after={{'status':'RETURNED','entries':{sheet.entries}}}")
#     db.commit();db.refresh(sheet);return _timesheet_out(sheet,db.get(Employee,sheet.employee_code))
# @router.post('/payments',status_code=201)
# def create_payment(data:PaymentIn,user:User=Depends(admin),db:Session=Depends(get_db)):
#     from .store import lock_domain
#     lock_domain(db,"salary",data.employeeCode)
#     e=db.get(Employee,data.employeeCode)
#     if not e:fail(404,"NOT_FOUND","Salarié introuvable.")
#     db.scalar(select(Employee.employee_code).where(Employee.employee_code==data.employeeCode).with_for_update())
#     if data.siteId and not db.get(Site,data.siteId): fail(404,"NOT_FOUND","Chantier introuvable.")
#     if data.status=="PAYE":
#         b=balance(db,data.employeeCode)
#         if data.amount>b['due']:fail(422,"AMOUNT_EXCEEDS_DUE","Le montant dépasse le reste à payer.",{"due":b['due']})
#     p=Payment(employee_code=data.employeeCode,amount=data.amount,note=data.note,payment_type=data.type,status=data.status,site_id=data.siteId,created_by=user.id);db.add(p);audit(db,user,"PAYMENT_CREATED",data.employeeCode,f"Paiement {data.amount} Ar; type={data.type}; statut={data.status}");db.commit();db.refresh(p);return payment_out(p,e)
# def payment_out(p,e):return {"id":str(p.id),"employeeCode":p.employee_code,"employeeName":f"{e.first_name} {e.last_name}" if e else p.employee_code,"amount":p.amount,"note":p.note or "","date":p.created_at.astimezone(TZ).date().isoformat(),"createdAt":iso(p.created_at),"type":p.payment_type,"status":p.status,"siteId":str(p.site_id) if p.site_id else None}
# @router.get('/payments')
# def payments(employeeCode:str|None=None,from_:date|None=Query(None,alias="from"),to_:date|None=Query(None,alias="to"),type_:str|None=Query(None,alias="type"),status:str|None=None,siteId:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
#     code=employeeCode
#     stmt=select(Payment).where(Payment.deleted_at.is_(None)).order_by(Payment.created_at.desc())
#     if code:stmt=stmt.where(Payment.employee_code==code)
#     if from_: stmt=stmt.where(func.date(Payment.created_at)>=from_)
#     if to_: stmt=stmt.where(func.date(Payment.created_at)<=to_)
#     if type_:stmt=stmt.where(Payment.payment_type==type_)
#     if status:
#         if status not in {"PAYE","EN_ATTENTE","ANNULE"}:fail(400,"VALIDATION_ERROR","Statut de paiement invalide.")
#         stmt=stmt.where(Payment.status==status)
#     if siteId:stmt=stmt.where(Payment.site_id==parse_uuid(siteId,"chantier"))
#     return [payment_out(p,db.get(Employee,p.employee_code)) for p in db.scalars(stmt)]
# @router.patch("/payments/{payment_id}")
# def edit_payment(payment_id:UUID,data:PaymentPatch,user:User=Depends(admin),db:Session=Depends(get_db)):
#     p=db.scalar(select(Payment).where(Payment.id==payment_id).with_for_update())
#     if not p or p.deleted_at is not None: fail(404,"NOT_FOUND","Paiement introuvable.")
#     fields=data.model_fields_set
#     before={"amount":p.amount,"note":p.note,"type":p.payment_type,"status":p.status,"siteId":str(p.site_id) if p.site_id else None}
#     amount=data.amount if "amount" in fields else p.amount
#     status=data.status if "status" in fields and data.status is not None else p.status
#     if status=="PAYE":
#         earned=int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==p.employee_code)) or 0)
#         paid_other=int(db.scalar(select(func.coalesce(func.sum(Payment.amount),0)).where(Payment.employee_code==p.employee_code,Payment.deleted_at.is_(None),Payment.status=="PAYE",Payment.id!=p.id)) or 0)
#         if amount>earned-paid_other:fail(422,"AMOUNT_EXCEEDS_DUE","Le montant dépasse le reste à payer.",{"due":max(0,earned-paid_other)})
#     if "amount" in fields:p.amount=amount
#     if "note" in fields:p.note=data.note
#     if "type" in fields and data.type is not None:p.payment_type=data.type.strip()
#     if "status" in fields and data.status is not None:p.status=data.status
#     if "siteId" in fields:
#         if data.siteId and not db.get(Site,data.siteId):fail(404,"NOT_FOUND","Chantier introuvable.")
#         p.site_id=data.siteId
#     after={"amount":p.amount,"note":p.note,"type":p.payment_type,"status":p.status,"siteId":str(p.site_id) if p.site_id else None}
#     audit(db,user,"PAYMENT_UPDATED",p.employee_code,f"Paiement {p.id}: avant={before}; après={after}")
#     db.commit();db.refresh(p);return payment_out(p,db.get(Employee,p.employee_code))
# @router.delete('/payments/{payment_id}',status_code=204)
# def soft_delete_payment(payment_id:str,data:dict=Body(...),user:User=Depends(admin),db:Session=Depends(get_db)):
#     from uuid import UUID
#     from .models import Payment
#     try: pid=UUID(payment_id)
#     except ValueError: fail(404,"NOT_FOUND","Paiement introuvable.")
#     payment=db.get(Payment,pid)
#     if not payment or payment.deleted_at is not None: fail(404,"NOT_FOUND","Paiement introuvable.")
#     reason=str(data.get("reason","")).strip()
#     if not reason: fail(400,"VALIDATION_ERROR","Le motif de suppression est obligatoire.")
#     payment.deleted_at=utcnow(); payment.deleted_by=user.id; payment.deletion_reason=reason
#     audit(db,user,"PAYMENT_SOFT_DELETED",payment.employee_code,f"Paiement {payment.amount} Ar supprimé (soft delete). Motif: {reason}")
#     db.commit()
# @router.get('/payments/deleted')
# def deleted_payments(employeeCode:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
#     stmt=select(Payment).where(Payment.deleted_at.is_not(None)).order_by(Payment.deleted_at.desc())
#     if employeeCode: stmt=stmt.where(Payment.employee_code==employeeCode)
#     result=[]
#     for payment in db.scalars(stmt):
#         item=payment_out(payment,db.get(Employee,payment.employee_code)); item.update(deletedAt=iso(payment.deleted_at),deletedBy=str(payment.deleted_by),deletionReason=payment.deletion_reason); result.append(item)
#     return result
# @router.get('/me/payments')
# def my_payments(user:User=Depends(employee),db:Session=Depends(get_db)):
#     stmt=select(Payment).where(Payment.employee_code==user.employee_code,Payment.deleted_at.is_(None)).order_by(Payment.created_at.desc())
#     return [payment_out(p,db.get(Employee,p.employee_code)) for p in db.scalars(stmt)]
# @router.get('/audit-logs')
# def audit_logs(action:str|None=None,from_:str|None=Query(None,alias='from'),to_:str|None=Query(None,alias='to'),limit:int=Query(200,ge=1,le=1000),user:User=Depends(admin),db:Session=Depends(get_db)):
#     from .models import AuditLog
#     stmt=select(AuditLog).order_by(AuditLog.created_at.desc()).limit(limit)
#     if action:stmt=stmt.where(AuditLog.action==action)
#     if from_:stmt=stmt.where(AuditLog.created_at>=datetime.fromisoformat(from_.replace('Z','+00:00')))
#     if to_:stmt=stmt.where(AuditLog.created_at<=datetime.fromisoformat(to_.replace('Z','+00:00')))
#     return [{"id":str(x.id),"createdAt":iso(x.created_at),"userLabel":x.user_label,"action":x.action,"targetId":x.target_id,"summary":x.summary} for x in db.scalars(stmt)]


# # from datetime import datetime, date, time, timedelta, timezone
# # from zoneinfo import ZoneInfo
# # from math import radians,sin,cos,asin,sqrt
# # from uuid import UUID
# # from fastapi import Body, APIRouter, Depends, Query
# # from fastapi.responses import Response
# # from pydantic import BaseModel, Field, field_validator
# # from sqlalchemy import select, func, and_, or_
# # from sqlalchemy.orm import Session, selectinload
# # from .core import get_db, current_user, admin, employee, fail, employee_payload, iso, audit, hash_password, settings
# # from .models import User, Employee, Workplace, EmployeeWorkplace, Attendance, AttendanceStatus, PunchSource, SalaryRecord, Payment, AppSettings, Role, Timesheet, Site, utcnow
# # router=APIRouter(tags=["application"])
# # TZ=ZoneInfo(settings.timezone_name)

# # def auto_close_attendance_tick(db: Session, now: datetime | None = None) -> bool:
# #     """Clôture les pointages restés ouverts à 17 h, heure locale, du lundi au vendredi.

# #     La clôture utilise l'heure planifiée (pas l'heure tardive de reprise du serveur),
# #     ce qui évite de rémunérer par erreur la soirée ou le week-end après un oubli.
# #     """
# #     from .store import lock_domain, remove, emit_after_commit

# #     current = (now or utcnow()).astimezone(timezone.utc)
# #     lock_domain(db, "attendance-auto-close", "weekday-17")
# #     opened = db.scalars(
# #         select(Attendance).where(Attendance.status == AttendanceStatus.EN_COURS).with_for_update()
# #     ).all()
# #     changed = False
# #     for attendance in opened:
# #         local_entry = attendance.entry_time.astimezone(TZ)
# #         # Une session n'est jamais clôturée avant son propre jour ouvré à 17 h.
# #         cutoff_local = datetime.combine(local_entry.date(), time(17, 0), tzinfo=TZ)
# #         if local_entry.weekday() >= 5 or local_entry >= cutoff_local:
# #             continue
# #         cutoff_utc = cutoff_local.astimezone(timezone.utc)
# #         if current < cutoff_utc:
# #             continue
# #         minutes = worked_minutes_between(attendance.entry_time, cutoff_utc)
# #         workday = local_entry.date()
# #         amount = calculate_daily_salary(db, attendance.employee_code, workday, minutes)
# #         attendance.exit_time = cutoff_utc
# #         attendance.status = AttendanceStatus.TERMINEE
# #         attendance.worked_minutes = minutes
# #         attendance.daily_salary = amount
# #         # Le modèle ne possède pas encore de source AUTO dédiée; EMPLOYEE conserve
# #         # la compatibilité de l'énumération actuelle. La session est clôturée serveur.
# #         attendance.exit_source = PunchSource.EMPLOYEE
# #         cumulative = int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount), 0)).where(
# #             SalaryRecord.employee_code == attendance.employee_code
# #         )) or 0)
# #         db.add(SalaryRecord(
# #             attendance_id=attendance.id,
# #             employee_code=attendance.employee_code,
# #             date=workday,
# #             minutes=minutes,
# #             amount=amount,
# #             cumulative_salary=cumulative + amount,
# #         ))
# #         remove(db, "attendance_tracking", str(attendance.id))
# #         changed = True
# #     if changed:
# #         emit_after_commit(db, {"type": "attendance.updated"})
# #     return changed
# # class EmployeeCreate(BaseModel):
# #     employeeCode:str|None=None; firstName:str; lastName:str; email:str|None=None; phone:str|None=None; position:str|None=""; hireDate:date|None=None; address:str|None=None; baseDailySalary:int=Field(default=0,ge=0); contractType:str="JOURNALIER"; monthlySalary:int|None=Field(default=None,gt=0); departmentIds:list[str]=Field(min_length=1); password:str=Field(min_length=6)
# #     @field_validator("contractType")
# #     @classmethod
# #     def valid_contract(cls,v):
# #         if v not in {"JOURNALIER","CDI"}: raise ValueError("contractType doit être JOURNALIER ou CDI")
# #         return v
# # class EmployeePatch(BaseModel): firstName:str|None=None; lastName:str|None=None; email:str|None=None; phone:str|None=None; position:str|None=None; hireDate:date|None=None; address:str|None=None; baseDailySalary:int|None=Field(default=None,ge=0); contractType:str|None=None; monthlySalary:int|None=Field(default=None,gt=0); departmentIds:list[str]|None=None
# # class ActiveIn(BaseModel): active:bool
# # class PasswordUpdate(BaseModel): newPassword:str=Field(min_length=6)
# # class WorkplaceIn(BaseModel): name:str; latitude:float=Field(ge=-90,le=90); longitude:float=Field(ge=-180,le=180); radiusMeters:int=Field(default=100,ge=1,le=100000); geofencingEnabled:bool=True
# # class WorkplacePatch(BaseModel): name:str|None=None; latitude:float|None=Field(default=None,ge=-90,le=90); longitude:float|None=Field(default=None,ge=-180,le=180); radiusMeters:int|None=Field(default=None,ge=1,le=100000); geofencingEnabled:bool|None=None
# # class Location(BaseModel): latitude:float=Field(ge=-90,le=90); longitude:float=Field(ge=-180,le=180); altitude:float|None=None; accuracy:float=Field(default=0,ge=0); address:str|None=None
# # class ClockIn(BaseModel): workplaceId:UUID; location:Location
# # class ClockOut(BaseModel): location:Location
# # class AdminClockIn(BaseModel): employeeCode:str=Field(min_length=1,max_length=30); workplaceId:UUID
# # class AdminClockOut(BaseModel): exitTime:datetime|None=None
# # class PaymentIn(BaseModel):
# #     employeeCode:str
# #     amount:int=Field(gt=0)
# #     note:str|None=None
# #     type:str=Field(default="SALAIRE",min_length=1,max_length=50)
# #     status:str=Field(default="PAYE")
# #     siteId:UUID|None=None
# #     @field_validator("status")
# #     @classmethod
# #     def valid_payment_status(cls,v):
# #         if v not in {"PAYE","EN_ATTENTE","ANNULE"}: raise ValueError("Statut de paiement invalide")
# #         return v
# # class PaymentPatch(BaseModel):
# #     amount:int|None=Field(default=None,gt=0)
# #     note:str|None=None
# #     type:str|None=Field(default=None,min_length=1,max_length=50)
# #     status:str|None=None
# #     siteId:UUID|None=None
# #     @field_validator("status")
# #     @classmethod
# #     def valid_patch_payment_status(cls,v):
# #         if v is not None and v not in {"PAYE","EN_ATTENTE","ANNULE"}: raise ValueError("Statut de paiement invalide")
# #         return v
# # class SettingsIn(BaseModel): dailySalary:int|None=Field(default=None,ge=0); normalWorkMinutes:int|None=Field(default=None,gt=0,le=1440); toleranceMinutes:int|None=Field(default=None,ge=0); normalEntryTime:str|None=None; presenceCheckEnabled:bool|None=None; presenceCheckIntervalMinutes:int|None=Field(default=None,ge=15,le=720); companyName:str|None=None; companyAddress:str|None=None; companyPhone:str|None=None; companyEmail:str|None=None; companyNif:str|None=None; companyStat:str|None=None; defaultTaxRate:float|None=Field(default=None,ge=0,le=100); documentFooter:str|None=None

# # def workplace_out(w): return {"id":str(w.id),"name":w.name,"latitude":float(w.latitude),"longitude":float(w.longitude),"radiusMeters":w.radius_meters,"geofencingEnabled":w.geofencing_enabled}
# # def haversine(lat1,lon1,lat2,lon2):
# #     r=6371000; a=radians(lat2-lat1); b=radians(lon2-lon1); h=sin(a/2)**2+cos(radians(lat1))*cos(radians(lat2))*sin(b/2)**2
# #     return 2*r*asin(sqrt(h))
# # def day_bounds(now=None):
# #     here=(now or utcnow()).astimezone(TZ); start=datetime.combine(here.date(),time.min,TZ).astimezone(timezone.utc); return here.date(),start,start+timedelta(days=1)
# # def worked_minutes_between(start: datetime, end: datetime) -> int:
# #     """Minutes écoulées moins le chevauchement avec la pause fixe 12:00–13:00 locale."""
# #     if start.tzinfo is None:
# #         start = start.replace(tzinfo=timezone.utc)
# #     if end.tzinfo is None:
# #         end = end.replace(tzinfo=timezone.utc)
# #     start_utc, end_utc = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
# #     elapsed = max(0, (end_utc - start_utc).total_seconds())
# #     cursor = start_utc.astimezone(TZ).date()
# #     last_day = end_utc.astimezone(TZ).date()
# #     lunch_seconds = 0
# #     while cursor <= last_day:
# #         if cursor.weekday() < 5:
# #             lunch_start = datetime.combine(cursor, time(12, 0), tzinfo=TZ).astimezone(timezone.utc)
# #             lunch_end = datetime.combine(cursor, time(13, 0), tzinfo=TZ).astimezone(timezone.utc)
# #             lunch_seconds += max(0, (min(end_utc, lunch_end) - max(start_utc, lunch_start)).total_seconds())
# #         cursor += timedelta(days=1)
# #     return max(0, round((elapsed - lunch_seconds) / 60))

# # def clamp_employee_exit_to_schedule(start: datetime, end: datetime) -> datetime:
# #     """Pour une sortie tardive, ne jamais compter après 17 h le jour ouvré de l'entrée."""
# #     local_start = start.astimezone(TZ)
# #     local_end = end.astimezone(TZ)
# #     cutoff = datetime.combine(local_start.date(), time(17, 0), tzinfo=TZ)
# #     if local_start.weekday() < 5 and local_start < cutoff and local_end >= cutoff:
# #         return cutoff.astimezone(timezone.utc)
# #     return end
# # def gps(w,loc):
# #     distance=round(haversine(float(w.latitude),float(w.longitude),loc.latitude,loc.longitude),1); within=distance<=w.radius_meters
# #     return {"employeeLatitude":loc.latitude,"employeeLongitude":loc.longitude,"departmentLatitude":float(w.latitude),"departmentLongitude":float(w.longitude),"withinRadius":within,"distance":distance,"radiusMeters":w.radius_meters}
# # def att_out(a,db,with_names=False):
# #     emp=db.get(Employee,a.employee_code); w=db.get(Workplace,a.workplace_id) if a.workplace_id else None
# #     from .store import rows
# #     site=next((x for x in rows(db,"sites") if x.get("id")==str(a.site_id)),None) if a.site_id else None
# #     result={"id":str(a.id),"employeeCode":a.employee_code,"workDate":a.entry_time.astimezone(TZ).date().isoformat(),"workplaceId":str(a.workplace_id) if a.workplace_id else None,"departmentName":a.department_name,"siteId":str(a.site_id) if a.site_id else None,"status":a.status.value,"entryTime":iso(a.entry_time),"exitTime":iso(a.exit_time),"workedMinutes":a.worked_minutes,"dailySalary":a.daily_salary,"entrySource":a.entry_source.value,"exitSource":a.exit_source.value if a.exit_source else None,"entryLocation":a.entry_location,"exitLocation":a.exit_location,"entryGpsCheck":a.entry_gps_check,"exitGpsCheck":a.exit_gps_check}
# #     if with_names:
# #         result.update(employeeName=f"{emp.first_name} {emp.last_name}" if emp else "",siteName=site.get("name") if site else None)
# #         cfg=db.get(AppSettings,1)
# #         tolerance=int(cfg.tolerance_minutes if cfg else 10)
# #         entry_time=(cfg.normal_entry_time if cfg else "08:00")
# #         try:
# #             hh,mm=map(int,entry_time.split(":")); scheduled=datetime.combine(a.entry_time.astimezone(TZ).date(),time(hh,mm),tzinfo=TZ)
# #             result["isLate"]=(a.entry_time.astimezone(TZ)>scheduled+timedelta(minutes=tolerance))
# #         except (ValueError,AttributeError): result["isLate"]=False
# #     return result
# # def balance(db,code):
# #     earned=db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==code)) or 0
# #     paid=db.scalar(select(func.coalesce(func.sum(Payment.amount),0)).where(Payment.employee_code==code,Payment.deleted_at.is_(None),Payment.status=="PAYE")) or 0
# #     return {"earned":int(earned),"paid":int(paid),"due":int(earned-paid)}
# # def ensure_employee_access(user,code):
# #     if user.role==Role.employee and user.employee_code!=code: fail(403,"FORBIDDEN","Accès réservé à vos données.")

# # def parse_uuid(value,label="identifiant"):
# #     try:return UUID(str(value))
# #     except (ValueError,TypeError,AttributeError):fail(400,"VALIDATION_ERROR",f"Le {label} est invalide.")

# # def check_workplace(db,code,wid):
# #     try: parsed=UUID(str(wid))
# #     except (ValueError,TypeError,AttributeError): fail(400,"VALIDATION_ERROR","Identifiant du lieu invalide.")
# #     w=db.get(Workplace,parsed)
# #     if not w: fail(404,"NOT_FOUND","Lieu de travail introuvable.")
# #     if not db.get(Employee,code) or not any(str(x.id)==str(w.id) for x in db.get(Employee,code).workplaces): fail(422,"DEPARTMENT_NOT_ALLOWED","Vous n'êtes pas autorisé à pointer sur ce lieu.")
# #     return w

# # def calculate_daily_salary(db,code,work_date,minutes):
# #     e=db.get(Employee,code); st=work_date
# #     prev=db.scalars(select(SalaryRecord.minutes).where(SalaryRecord.employee_code==code,SalaryRecord.date==st)).all(); all_minutes=sum(prev)+minutes
# #     cfg=db.get(AppSettings,1); normal=cfg.normal_work_minutes if cfg else 480
# #     from math import floor
# #     total=floor(e.base_daily_salary*min(all_minutes,normal)/normal+0.5) if normal else 0
# #     previously=sum(db.scalars(select(SalaryRecord.amount).where(SalaryRecord.employee_code==code,SalaryRecord.date==st)).all())
# #     return max(0,total-previously)

# # @router.get('/employees')
# # def employees(active:bool|None=None,q:str|None=None,departmentId:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     stmt=select(Employee).options(selectinload(Employee.workplaces)).order_by(Employee.last_name,Employee.first_name)
# #     if active is not None: stmt=stmt.where(Employee.active==active)
# #     if q: stmt=stmt.where((Employee.first_name.ilike(f"%{q}%"))|(Employee.last_name.ilike(f"%{q}%"))|(Employee.employee_code.ilike(f"%{q}%")))
# #     if departmentId: stmt=stmt.join(Employee.workplaces).where(Workplace.id==parse_uuid(departmentId,"lieu de travail"))
# #     return [employee_payload(e,db) for e in db.scalars(stmt).unique()]
# # @router.get('/employees/{code}')
# # def get_employee(code:str,user:User=Depends(current_user),db:Session=Depends(get_db)):
# #     ensure_employee_access(user,code); e=db.scalar(select(Employee).options(selectinload(Employee.workplaces)).where(Employee.employee_code==code))
# #     if not e: fail(404,"NOT_FOUND","Salarié introuvable.")
# #     return employee_payload(e,db)
# # @router.get('/me/employee')
# # def my_employee(user:User=Depends(employee),db:Session=Depends(get_db)): return get_employee(user.employee_code,user,db)
# # @router.post('/employees',status_code=201)
# # def create_employee(data:EmployeeCreate,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     seq=db.execute(__import__("sqlalchemy").text("SELECT nextval('employee_number_seq')")).scalar_one()
# #     employee_number=f"ID-{seq:03d}"
# #     # Nouveau formulaire: aucun code public n'est demandé. Les clients antérieurs
# #     # peuvent encore transmettre un code de connexion existant sans le réécrire.
# #     code=(data.employeeCode or "").strip() or employee_number
# #     if len(code)>30: fail(400,"VALIDATION_ERROR","Le code de connexion est limité à 30 caractères.")
# #     if not data.firstName.strip() or not data.lastName.strip(): fail(400,"VALIDATION_ERROR","Le prénom et le nom sont obligatoires.")
# #     if db.scalar(select(Employee.employee_code).where(func.lower(Employee.employee_code)==code.lower())): fail(409,"EMPLOYEE_CODE_TAKEN","Cet identifiant est déjà utilisé par un autre salarié.")
# #     ws=[]
# #     for wid in data.departmentIds:
# #         w=db.get(Workplace,parse_uuid(wid,"lieu de travail"))
# #         if not w: fail(400,"VALIDATION_ERROR","Un lieu de travail est invalide.")
# #         ws.append(w)
# #     email=data.email.strip().lower() if data.email and data.email.strip() else None
# #     if email and db.scalar(select(User.id).where(func.lower(User.email)==email)): fail(409,"EMAIL_TAKEN","Cette adresse e-mail est déjà utilisée.")
# #     if data.contractType=="CDI" and not data.monthlySalary: fail(400,"VALIDATION_ERROR","Le salaire mensuel est obligatoire pour un contrat CDI.")
# #     e=Employee(employee_code=code,employee_number=employee_number,first_name=data.firstName.strip(),last_name=data.lastName.strip(),email=email,phone=data.phone,position=data.position or "",hire_date=data.hireDate,address=data.address,base_daily_salary=data.baseDailySalary,contract_type=data.contractType,monthly_salary=data.monthlySalary,workplaces=ws)
# #     db.add(e); db.flush(); db.add(User(role=Role.employee,employee_code=code,email=email,password_hash=hash_password(data.password))); audit(db,user,"EMPLOYEE_CREATED",code,f"Salarié {e.first_name} {e.last_name} ({code}) créé"); db.commit(); return employee_payload(e,db)
# # @router.patch('/employees/{code}')
# # def patch_employee(code:str,data:EmployeePatch,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from .store import lock_domain
# #     lock_domain(db,"employees",code)
# #     e=db.get(Employee,code)
# #     if not e: fail(404,"NOT_FOUND","Salarié introuvable.")
# #     account=db.scalar(select(User).where(User.employee_code==code))
# #     fields=data.model_fields_set
# #     for field,key in [("firstName","first_name"),("lastName","last_name"),("email","email"),("phone","phone"),("position","position"),("hireDate","hire_date"),("address","address"),("baseDailySalary","base_daily_salary"),("contractType","contract_type"),("monthlySalary","monthly_salary")]:
# #         if field in fields:
# #             v=getattr(data,field)
# #             if field in ("firstName","lastName") and (v is None or not v.strip()): fail(400,"VALIDATION_ERROR","Le prénom et le nom ne peuvent pas être vides.")
# #             if field=="baseDailySalary" and v is None: fail(400,"VALIDATION_ERROR","Le salaire journalier ne peut pas être nul.")
# #             if field=="email":
# #                 email=v.strip().lower() if v and v.strip() else None
# #                 if email and db.scalar(select(User.id).where(func.lower(User.email)==email,User.id!=account.id if account else True)): fail(409,"EMAIL_TAKEN","Cette adresse e-mail est déjà utilisée.")
# #                 e.email=email
# #                 if account: account.email=email
# #             else: setattr(e,key,v.strip() if field in ("firstName","lastName") else (v or "" if field=="position" else v))
# #     if "contractType" in fields and data.contractType not in {"JOURNALIER","CDI"}: fail(400,"VALIDATION_ERROR","Le type de contrat doit être JOURNALIER ou CDI.")
# #     if e.contract_type=="CDI" and not e.monthly_salary: fail(400,"VALIDATION_ERROR","Le salaire mensuel est obligatoire pour un contrat CDI.")
# #     if "departmentIds" in fields:
# #         if data.departmentIds is None: fail(400,"VALIDATION_ERROR","Au moins un lieu de travail est requis.")
# #         if not data.departmentIds: fail(400,"VALIDATION_ERROR","Au moins un lieu de travail est requis.")
# #         selected=[db.get(Workplace,parse_uuid(i,"lieu de travail")) for i in data.departmentIds]
# #         if any(w is None for w in selected): fail(400,"VALIDATION_ERROR","Un lieu de travail est invalide.")
# #         e.workplaces=selected
# #     audit(db,user,"EMPLOYEE_UPDATED",code,"Fiche salarié modifiée");db.commit();return employee_payload(e,db)
# # @router.patch('/employees/{code}/active',status_code=204)
# # def active_employee(code:str,data:ActiveIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from .store import lock_domain
# #     lock_domain(db,"employees",code)
# #     e=db.get(Employee,code); u=db.scalar(select(User).where(User.employee_code==code))
# #     if not e or not u:fail(404,"NOT_FOUND","Salarié introuvable.")
# #     e.active=data.active;u.active=data.active;u.token_version+=1
# #     if not data.active: db.execute(__import__('sqlalchemy').update(__import__('app.models',fromlist=['RefreshToken']).RefreshToken).where(__import__('app.models',fromlist=['RefreshToken']).RefreshToken.user_id==u.id).values(revoked_at=utcnow()))
# #     audit(db,user,"EMPLOYEE_ENABLED" if data.active else "EMPLOYEE_DISABLED",code,"Statut du salarié modifié");uid=str(u.id);db.commit()
# #     if not data.active:
# #         from .store import emit_after_commit
# #         emit_after_commit(db,{"type":"session.revoked"},{uid})
# # @router.put('/employees/{code}/password',status_code=204)
# # def employee_password(code:str,data:PasswordUpdate,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from .store import lock_domain
# #     lock_domain(db,"employees",code)
# #     u=db.scalar(select(User).where(User.employee_code==code))
# #     if not u:fail(404,"NOT_FOUND","Salarié introuvable.")
# #     u.password_hash=hash_password(data.newPassword);u.token_version+=1
# #     from .models import RefreshToken
# #     db.execute(__import__('sqlalchemy').update(RefreshToken).where(RefreshToken.user_id==u.id).values(revoked_at=utcnow()))
# #     audit(db,user,"EMPLOYEE_PASSWORD_CHANGED",code,"Mot de passe de salarié modifié");uid=str(u.id);db.commit()
# #     from .store import emit_after_commit
# #     emit_after_commit(db,{"type":"session.revoked"},{uid})
# # @router.delete('/employees/{code}',status_code=204)
# # def delete_employee(code:str,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from .store import lock_domain
# #     lock_domain(db,"employees",code)
# #     e=db.get(Employee,code)
# #     if not e:fail(404,"NOT_FOUND","Salarié introuvable.")
# #     if db.scalar(select(Attendance.id).where(Attendance.employee_code==code).limit(1)) or db.scalar(select(Payment.id).where(Payment.employee_code==code).limit(1)):fail(409,"HAS_HISTORY","Ce salarié possède un historique. Désactivez-le plutôt.")
# #     u=db.scalar(select(User).where(User.employee_code==code))
# #     if u:
# #         from .store import rows,save,remove
# #         uid=str(u.id)
# #         for chat in rows(db,"chats"):
# #             if chat.get("directUserId")==uid:
# #                 chat_id=str(chat.get("id"))
# #                 for m in rows(db,"messages"):
# #                     if m.get("chatId")==chat_id: remove(db,"messages",str(m.get("id")))
# #                 for r in rows(db,"reads"):
# #                     if r.get("chatId")==chat_id: remove(db,"reads",f"{chat_id}:{r.get('userId')}")
# #                 remove(db,"chats",chat_id)
# #             elif uid in chat.get("memberIds",[]):
# #                 chat["memberIds"]=[x for x in chat.get("memberIds",[]) if x!=uid];save(db,"chats",chat,str(chat["id"]))
# #         for domain in ("site_members","leaves","attendance_tracking"):
# #             for item in rows(db,domain):
# #                 if item.get("employeeCode")==code or (domain=="attendance_tracking" and item.get("employeeCode")==code):remove(db,domain,str(item.get("id") or item.get("attendanceId")))
# #     else: uid=None
# #     audit(db,user,"EMPLOYEE_DELETED",code,f"Salarié {e.first_name} {e.last_name} ({code}) supprimé");db.delete(e);db.commit()
# #     if uid:
# #         from .store import emit_after_commit
# #         emit_after_commit(db,{"type":"session.revoked"},{uid})
# # @router.get('/employees/{code}/balance')
# # def employee_balance(code:str,user:User=Depends(current_user),db:Session=Depends(get_db)):ensure_employee_access(user,code);return balance(db,code)
# # @router.get('/me/balance')
# # def my_balance(user:User=Depends(employee),db:Session=Depends(get_db)):return balance(db,user.employee_code)

# # @router.get('/workplaces')
# # def workplaces(user:User=Depends(current_user),db:Session=Depends(get_db)):
# #     stmt=select(Workplace).order_by(Workplace.name)
# #     if user.role==Role.employee:
# #         employee_row=db.get(Employee,user.employee_code)
# #         if not employee_row:return []
# #         return [workplace_out(w) for w in employee_row.workplaces]
# #     return [workplace_out(w) for w in db.scalars(stmt)]
# # @router.post('/workplaces',status_code=201)
# # def create_workplace(data:WorkplaceIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     w=Workplace(name=data.name,latitude=data.latitude,longitude=data.longitude,radius_meters=data.radiusMeters,geofencing_enabled=data.geofencingEnabled);db.add(w);db.flush();audit(db,user,"WORKPLACE_CREATED",w.id,w.name);db.commit();return workplace_out(w)
# # @router.patch('/workplaces/{wid}')
# # def update_workplace(wid:str,data:WorkplacePatch,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from .store import lock_domain
# #     lock_domain(db,"workplaces",wid)
# #     w=db.get(Workplace,parse_uuid(wid,"lieu de travail"));
# #     if not w:fail(404,"NOT_FOUND","Lieu de travail introuvable.")
# #     for src,dst in [("name","name"),("latitude","latitude"),("longitude","longitude"),("radiusMeters","radius_meters"),("geofencingEnabled","geofencing_enabled")]:
# #         if src in data.model_fields_set:
# #             value=getattr(data,src)
# #             if value is None: fail(400,"VALIDATION_ERROR",f"Le champ {src} ne peut pas être nul.")
# #             if src=="name" and not value.strip(): fail(400,"VALIDATION_ERROR","Le nom du lieu est obligatoire.")
# #             setattr(w,dst,value.strip() if src=="name" else value)
# #     audit(db,user,"WORKPLACE_UPDATED",w.id,w.name);db.commit();return workplace_out(w)
# # @router.delete('/workplaces/{wid}',status_code=204)
# # def delete_workplace(wid:str,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from .store import lock_domain,rows,save
# #     lock_domain(db,"workplaces",wid)
# #     w=db.get(Workplace,parse_uuid(wid,"lieu de travail"));
# #     if not w:fail(404,"NOT_FOUND","Lieu de travail introuvable.")
# #     for site in rows(db,"sites"):
# #         if site.get("workplaceId")==str(w.id): site["workplaceId"]=None;save(db,"sites",site,str(site["id"]))
# #     audit(db,user,"WORKPLACE_DELETED",w.id,w.name);db.delete(w);db.commit()
# # @router.get('/settings')
# # def get_settings(user:User=Depends(current_user),db:Session=Depends(get_db)):
# #     s=db.get(AppSettings,1)
# #     if not s:return {"dailySalary":20000,"normalWorkMinutes":480,"toleranceMinutes":10,"normalEntryTime":"08:00","presenceCheckEnabled":True,"presenceCheckIntervalMinutes":60,"companyName":"","companyAddress":"","companyPhone":"","companyEmail":"","companyNif":"","companyStat":"","defaultTaxRate":0,"documentFooter":""}
# #     return settings_out(s)
# # def settings_out(s):return {"dailySalary":s.daily_salary,"normalWorkMinutes":s.normal_work_minutes,"toleranceMinutes":s.tolerance_minutes,"normalEntryTime":s.normal_entry_time,"presenceCheckEnabled":s.presence_check_enabled,"presenceCheckIntervalMinutes":s.presence_check_interval_minutes,"companyName":s.company_name or "","companyAddress":s.company_address or "","companyPhone":s.company_phone or "","companyEmail":s.company_email or "","companyNif":s.company_nif or "","companyStat":s.company_stat or "","defaultTaxRate":float(s.default_tax_rate or 0),"documentFooter":s.document_footer or ""}
# # @router.put('/settings')
# # def put_settings(data:SettingsIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     s=db.get(AppSettings,1) or AppSettings(id=1);db.add(s)
# #     for a,b in [("dailySalary","daily_salary"),("normalWorkMinutes","normal_work_minutes"),("toleranceMinutes","tolerance_minutes"),("normalEntryTime","normal_entry_time"),("presenceCheckEnabled","presence_check_enabled"),("presenceCheckIntervalMinutes","presence_check_interval_minutes"),("companyName","company_name"),("companyAddress","company_address"),("companyPhone","company_phone"),("companyEmail","company_email"),("companyNif","company_nif"),("companyStat","company_stat"),("defaultTaxRate","default_tax_rate"),("documentFooter","document_footer")]:
# #         if a in data.model_fields_set:
# #             value=getattr(data,a)
# #             if value is None and not (a.startswith("company") or a=="documentFooter"):
# #                 fail(400,"VALIDATION_ERROR",f"Le champ {a} ne peut pas être nul.")
# #             if a=="normalEntryTime" and value is not None:
# #                 try: datetime.strptime(value,"%H:%M")
# #                 except ValueError: fail(400,"VALIDATION_ERROR","Heure d'entrée invalide (HH:mm).")
# #             if a.startswith("company") or a=="documentFooter": value=value or ""
# #             setattr(s,b,value)
# #     audit(db,user,"SETTINGS_UPDATED",1,"Paramètres modifiés");db.commit();return settings_out(s)

# # @router.post('/attendance/clock-in')
# # def clock_in(data:ClockIn,user:User=Depends(employee),db:Session=Depends(get_db)):
# #     code=user.employee_code
# #     emp=db.get(Employee,code)
# #     if emp and emp.contract_type=="CDI": fail(403,"CONTRACT_USES_TIMESHEET","Le contrat CDI utilise le Timesheet hebdomadaire, pas le pointage direct.")
# #     from .store import lock_domain
# #     lock_domain(db,"attendance",code)
# #     if db.scalar(select(Attendance.id).where(Attendance.employee_code==code,Attendance.status==AttendanceStatus.EN_COURS)):fail(409,"ALREADY_CLOCKED_IN","Vous avez déjà un pointage en cours.")
# #     w=check_workplace(db,code,data.workplaceId);check=gps(w,data.location)
# #     if w.geofencing_enabled and not check['withinRadius']:fail(422,"GPS_OUT_OF_RANGE","Pointage refusé — vous êtes en dehors du rayon autorisé.",{"distance":check['distance'],"radiusMeters":w.radius_meters})
# #     at=Attendance(employee_code=code,workplace_id=w.id,department_name=w.name,status=AttendanceStatus.EN_COURS,entry_time=utcnow(),entry_source=PunchSource.EMPLOYEE,entry_location=data.location.model_dump(),entry_gps_check=check)
# #     from .sites_api import _effective_site_id
# #     site_id=_effective_site_id(db,w.id,at.entry_time,None)
# #     if site_id:
# #         try: at.site_id=UUID(site_id)
# #         except (ValueError,TypeError): pass
# #     db.add(at);db.commit();db.refresh(at)
# #     from .store import emit_after_commit
# #     emit_after_commit(db,{"type":"attendance.updated"})
# #     return {"attendance":att_out(at,db),"gpsCheck":check}
# # @router.post('/attendance/clock-out')
# # def clock_out(data:ClockOut,user:User=Depends(employee),db:Session=Depends(get_db)):
# #     from .store import lock_domain
# #     lock_domain(db,"attendance",user.employee_code)
# #     at=db.scalar(select(Attendance).where(Attendance.employee_code==user.employee_code,Attendance.status==AttendanceStatus.EN_COURS).with_for_update())
# #     if not at:fail(409,"NO_OPEN_SESSION","Aucun pointage en cours.")
# #     w=db.get(Workplace,at.workplace_id) if at.workplace_id else None; check=gps(w,data.location) if w else {"withinRadius":True,"distance":0,"radiusMeters":0,"location":data.location.model_dump()}
# #     now=clamp_employee_exit_to_schedule(at.entry_time,utcnow());mins=worked_minutes_between(at.entry_time,now);workday=at.entry_time.astimezone(TZ).date();amount=calculate_daily_salary(db,user.employee_code,workday,mins)
# #     at.exit_time=now;at.status=AttendanceStatus.TERMINEE;at.worked_minutes=mins;at.daily_salary=amount;at.exit_source=PunchSource.EMPLOYEE;at.exit_location=data.location.model_dump();at.exit_gps_check=check
# #     prev=int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==user.employee_code)) or 0);db.add(SalaryRecord(attendance_id=at.id,employee_code=user.employee_code,date=workday,minutes=mins,amount=amount,cumulative_salary=prev+amount))
# #     from .store import emit_after_commit, remove
# #     remove(db,"attendance_tracking",str(at.id))
# #     db.commit()
# #     emit_after_commit(db,{"type":"attendance.updated"})
# #     return {"workedMinutes":mins,"dailySalary":amount,"gpsCheck":check}
# # @router.get('/me/attendance/today')
# # def today_att(user:User=Depends(employee),db:Session=Depends(get_db)):
# #     d,start,end=day_bounds()
# #     rows=db.scalars(select(Attendance).where(
# #         Attendance.employee_code==user.employee_code,
# #         or_(and_(Attendance.entry_time>=start,Attendance.entry_time<end), Attendance.status==AttendanceStatus.EN_COURS)
# #     ).order_by(Attendance.entry_time)).all()
# #     return [att_out(a,db) for a in rows]
# # @router.get('/me/attendance')
# # def my_att(limit:int=Query(60,ge=1,le=300),user:User=Depends(employee),db:Session=Depends(get_db)):
# #     rows=db.scalars(select(Attendance).where(Attendance.employee_code==user.employee_code).order_by(Attendance.entry_time.desc()).limit(limit)).all();return [att_out(a,db) for a in rows]
# # def _attendance_stmt(date_:str|None,from_:str|None,to_:str|None,employeeCode:str|None,siteId:str|None,status:str|None):
# #     stmt=select(Attendance)
# #     def valid_day(v,label):
# #         try:return date.fromisoformat(v)
# #         except (ValueError,TypeError):fail(400,"VALIDATION_ERROR",f"La date {label} est invalide.")
# #     if date_ and (from_ or to_): fail(400,"VALIDATION_ERROR","Utilisez date ou from/to, pas les deux.")
# #     if date_:
# #         target=valid_day(date_,"date"); ds=datetime.combine(target,time.min,TZ).astimezone(timezone.utc); de=datetime.combine(target+timedelta(days=1),time.min,TZ).astimezone(timezone.utc);stmt=stmt.where(Attendance.entry_time>=ds,Attendance.entry_time<de)
# #     if from_:
# #         target=valid_day(from_,"from"); ds=datetime.combine(target,time.min,TZ).astimezone(timezone.utc);stmt=stmt.where(Attendance.entry_time>=ds)
# #     if to_:
# #         target=valid_day(to_,"to"); de=datetime.combine(target+timedelta(days=1),time.min,TZ).astimezone(timezone.utc);stmt=stmt.where(Attendance.entry_time<de)
# #     if from_ and to_ and valid_day(from_,"from")>valid_day(to_,"to"): fail(400,"VALIDATION_ERROR","La date from doit précéder to.")
# #     if employeeCode: stmt=stmt.where(Attendance.employee_code==employeeCode)
# #     if siteId: stmt=stmt.where(Attendance.site_id==parse_uuid(siteId,"chantier"))
# #     if status:
# #         status=status.upper()
# #         if status not in {x.value for x in AttendanceStatus}: fail(400,"VALIDATION_ERROR","Statut de présence invalide.")
# #         stmt=stmt.where(Attendance.status==AttendanceStatus(status))
# #     return stmt

# # @router.get('/attendance')
# # def list_att(date_:str|None=Query(None,alias='date'),from_:str|None=Query(None,alias='from'),to_:str|None=Query(None,alias='to'),employeeCode:str|None=None,siteId:str|None=None,status:str|None=None,limit:int=Query(500,ge=1,le=1000),user:User=Depends(admin),db:Session=Depends(get_db)):
# #     stmt=_attendance_stmt(date_,from_,to_,employeeCode,siteId,status).order_by(Attendance.entry_time.asc()).limit(limit)
# #     return [att_out(a,db,True) for a in db.scalars(stmt)]

# # @router.get('/attendance/totals')
# # def attendance_totals(date_:str|None=Query(None,alias='date'),from_:str|None=Query(None,alias='from'),to_:str|None=Query(None,alias='to'),employeeCode:str|None=None,siteId:str|None=None,status:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     stmt=_attendance_stmt(date_,from_,to_,employeeCode,siteId,status)
# #     rows=db.scalars(stmt.order_by(Attendance.entry_time)).all(); grouped={}
# #     for a in rows:
# #         key=(a.employee_code,a.entry_time.astimezone(TZ).date().isoformat())
# #         if key not in grouped:
# #             emp=db.get(Employee,a.employee_code); grouped[key]={"employeeCode":a.employee_code,"employeeName":f"{emp.first_name} {emp.last_name}" if emp else a.employee_code,"date":key[1],"totalMinutes":0}
# #         grouped[key]["totalMinutes"]+=int(a.worked_minutes or 0)
# #     result=list(grouped.values())
# #     for x in result:x["totalHours"]=round(x["totalMinutes"]/60,2)
# #     return result
# # @router.post('/admin/attendance/clock-in')
# # def admin_clock_in(data:AdminClockIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     code=data.employeeCode.strip(); emp=db.get(Employee,code)
# #     if not emp:fail(404,"NOT_FOUND","Salarié introuvable.")
# #     if emp.contract_type=="CDI": fail(403,"CONTRACT_USES_TIMESHEET","Le contrat CDI utilise le Timesheet hebdomadaire, pas le pointage direct.")
# #     if not emp.active:fail(422,"ACCOUNT_DISABLED","Ce salarié est désactivé.")
# #     from .store import lock_domain
# #     lock_domain(db,"attendance",code)
# #     w=db.get(Workplace,data.workplaceId)
# #     if not w:fail(404,"NOT_FOUND","Lieu de travail introuvable.")
# #     if db.scalar(select(Attendance.id).where(Attendance.employee_code==code,Attendance.status==AttendanceStatus.EN_COURS)):fail(409,"ALREADY_CLOCKED_IN","Ce salarié a déjà un pointage en cours.")
# #     a=Attendance(employee_code=code,workplace_id=w.id,department_name=w.name,entry_time=utcnow(),entry_source=PunchSource.ADMIN)
# #     from .store import emit_after_commit
# #     from .sites_api import _effective_site_id
# #     site_id=_effective_site_id(db,w.id,a.entry_time,None)
# #     if site_id:
# #         try:a.site_id=UUID(site_id)
# #         except (ValueError,TypeError):pass
# #     db.add(a);db.flush();audit(db,user,"ATTENDANCE_CREATED",a.id,f"Pointage démarré à distance pour {emp.first_name} {emp.last_name} ({w.name})");attendance_id=str(a.id);db.commit();emit_after_commit(db,{"type":"attendance.updated"});return {"id":attendance_id}
# # @router.post('/admin/attendance/{aid}/clock-out')
# # def admin_clock_out(aid:UUID,data:AdminClockOut,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     a=db.get(Attendance,aid);
# #     if not a:fail(404,"NOT_FOUND","Pointage introuvable.")
# #     from .store import lock_domain
# #     lock_domain(db,"attendance",a.employee_code)
# #     a=db.scalar(select(Attendance).where(Attendance.id==aid).with_for_update())
# #     if a.status!=AttendanceStatus.EN_COURS:fail(409,"ALREADY_FINISHED","Ce pointage est déjà terminé.")
# #     exit_time=data.exitTime or utcnow()
# #     if exit_time.tzinfo is None: exit_time=exit_time.replace(tzinfo=TZ)
# #     if exit_time<a.entry_time or exit_time>utcnow():fail(400,"VALIDATION_ERROR","Heure de sortie invalide.")
# #     mins=worked_minutes_between(a.entry_time,exit_time);d=a.entry_time.astimezone(TZ).date();amount=calculate_daily_salary(db,a.employee_code,d,mins);a.exit_time=exit_time;a.status=AttendanceStatus.TERMINEE;a.worked_minutes=mins;a.daily_salary=amount;a.exit_source=PunchSource.ADMIN
# #     prev=int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==a.employee_code)) or 0);db.add(SalaryRecord(attendance_id=a.id,employee_code=a.employee_code,date=d,minutes=mins,amount=amount,cumulative_salary=prev+amount));audit(db,user,"ATTENDANCE_UPDATED",a.id,"Pointage arrêté à distance")
# #     from .store import emit_after_commit, remove
# #     remove(db,"attendance_tracking",str(a.id))
# #     db.commit()
# #     emit_after_commit(db,{"type":"attendance.updated"})
# #     return {"workedMinutes":mins,"dailySalary":amount}
# # @router.get('/me/salary')
# # def my_salary(user:User=Depends(employee),db:Session=Depends(get_db)):
# #     rows=db.scalars(select(SalaryRecord).where(SalaryRecord.employee_code==user.employee_code).order_by(SalaryRecord.created_at.desc())).all();bal=balance(db,user.employee_code);return {"records":[{"id":str(r.id),"employeeCode":r.employee_code,"attendanceId":str(r.attendance_id),"workDate":r.date.isoformat(),"workedMinutes":r.minutes,"dailySalary":r.amount,"cumulativeSalary":r.cumulative_salary,"createdAt":iso(r.created_at)} for r in rows],**bal,"totalMinutes":sum(r.minutes for r in rows)}
# # @router.get('/salary/summary')
# # def salary_summary(user:User=Depends(admin),db:Session=Depends(get_db)):
# #     result=[]; totals={"earned":0,"paid":0,"due":0}
# #     for e in db.scalars(select(Employee).order_by(Employee.last_name,Employee.first_name)):
# #         b=balance(db,e.employee_code);result.append({"employee":employee_payload(e,db),**b});
# #         for k in totals:totals[k]+=b[k]
# #     return {"rows":result,"totals":totals}
# # class TimesheetEntryIn(BaseModel):
# #     hours:float=Field(ge=0,le=24)
# #     note:str|None=Field(default=None,max_length=500)
# # class TimesheetSaveIn(BaseModel): entries:list[TimesheetEntryIn]=Field(min_length=7,max_length=7)
# # class TimesheetRejectIn(BaseModel): reason:str=Field(min_length=3,max_length=1000)
# # def _timesheet_out(sheet, employee_row=None):
# #     return {"id":str(sheet.id),"employeeCode":sheet.employee_code,"employeeName":f"{employee_row.first_name} {employee_row.last_name}" if employee_row else None,"weekStart":sheet.week_start.isoformat(),"entries":sheet.entries,"status":sheet.status,"submittedAt":iso(sheet.submitted_at),"approvedAt":iso(sheet.approved_at),"approvedBy":str(sheet.approved_by) if sheet.approved_by else None,"managerNote":sheet.manager_note,"totalHours":sum(float(e.get("hours",0)) for e in sheet.entries)}
# # def _require_employee(db, code):
# #     emp=db.get(Employee,code)
# #     if not emp: fail(404,"NOT_FOUND","Salarié introuvable.")
# #     return emp
# # @router.get('/me/timesheets')
# # def my_timesheets(user:User=Depends(employee),db:Session=Depends(get_db)):
# #     _require_employee(db,user.employee_code)
# #     sheets=db.scalars(select(Timesheet).where(Timesheet.employee_code==user.employee_code).order_by(Timesheet.week_start.desc()).limit(52)).all()
# #     return [_timesheet_out(x) for x in sheets]
# # @router.put('/me/timesheets/{week_start}')
# # def save_my_timesheet(week_start:date,data:TimesheetSaveIn,user:User=Depends(employee),db:Session=Depends(get_db)):
# #     _require_employee(db,user.employee_code)
# #     if week_start.weekday()!=0: fail(400,"VALIDATION_ERROR","La semaine doit commencer un lundi.")
# #     from .store import lock_domain
# #     lock_domain(db,"timesheet",f"{user.employee_code}:{week_start.isoformat()}")
# #     sheet=db.scalar(select(Timesheet).where(Timesheet.employee_code==user.employee_code,Timesheet.week_start==week_start).with_for_update())
# #     if sheet and sheet.status not in {"DRAFT","RETURNED"}: fail(409,"TIMESHEET_LOCKED","Une feuille soumise ou approuvée ne peut plus être modifiée.")
# #     entries=[{"hours":float(e.hours),"note":(e.note or "").strip()} for e in data.entries]
# #     if not sheet: sheet=Timesheet(employee_code=user.employee_code,week_start=week_start,entries=entries,status="DRAFT");db.add(sheet)
# #     else: sheet.entries=entries;sheet.status="DRAFT";sheet.manager_note=None
# #     db.commit();db.refresh(sheet);return _timesheet_out(sheet)
# # @router.post('/me/timesheets/{week_start}/submit')
# # def submit_my_timesheet(week_start:date,user:User=Depends(employee),db:Session=Depends(get_db)):
# #     _require_employee(db,user.employee_code)
# #     sheet=db.scalar(select(Timesheet).where(Timesheet.employee_code==user.employee_code,Timesheet.week_start==week_start).with_for_update())
# #     if not sheet: fail(404,"NOT_FOUND","Enregistrez d’abord votre feuille de temps.")
# #     if sheet.status not in {"DRAFT","RETURNED"}: fail(409,"TIMESHEET_LOCKED","Cette feuille a déjà été soumise.")
# #     if sum(float(e.get("hours",0)) for e in sheet.entries)<=0: fail(400,"VALIDATION_ERROR","Saisissez au moins une heure avant de soumettre.")
# #     sheet.status="SUBMITTED";sheet.submitted_at=utcnow();sheet.manager_note=None;db.commit();db.refresh(sheet);return _timesheet_out(sheet)
# # @router.get('/admin/timesheets')
# # def list_timesheets(status:str="SUBMITTED",employeeCode:str|None=None,from_:date|None=Query(None,alias="from"),to_:date|None=Query(None,alias="to"),user:User=Depends(admin),db:Session=Depends(get_db)):
# #     if status not in {"DRAFT","SUBMITTED","RETURNED","APPROVED","ALL"}: fail(400,"VALIDATION_ERROR","Filtre de statut invalide.")
# #     stmt=select(Timesheet).order_by(Timesheet.week_start.desc(),Timesheet.submitted_at.asc())
# #     if status!="ALL": stmt=stmt.where(Timesheet.status==status)
# #     if employeeCode: stmt=stmt.where(Timesheet.employee_code==employeeCode)
# #     if from_: stmt=stmt.where(Timesheet.week_start>=from_)
# #     if to_: stmt=stmt.where(Timesheet.week_start<=to_)
# #     result=[]
# #     for sh in db.scalars(stmt.limit(500)):
# #         result.append(_timesheet_out(sh,db.get(Employee,sh.employee_code)))
# #     return result
# # @router.post('/admin/timesheets/{sheet_id}/approve')
# # def approve_timesheet(sheet_id:UUID,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     sheet=db.scalar(select(Timesheet).where(Timesheet.id==sheet_id).with_for_update())
# #     if not sheet: fail(404,"NOT_FOUND","Timesheet introuvable.")
# #     if sheet.status!="SUBMITTED": fail(409,"INVALID_TIMESHEET_STATE","Seules les feuilles soumises peuvent être validées.")
# #     sheet.status="APPROVED";sheet.approved_at=utcnow();sheet.approved_by=user.id;sheet.manager_note=None
# #     audit(db,user,"TIMESHEET_APPROVED",sheet.employee_code,f"Timesheet semaine {sheet.week_start.isoformat()} validée ({sum(float(e.get('hours',0)) for e in sheet.entries)} h)")
# #     db.commit();db.refresh(sheet);return _timesheet_out(sheet,db.get(Employee,sheet.employee_code))
# # @router.post('/admin/timesheets/{sheet_id}/return')
# # def return_timesheet(sheet_id:UUID,data:TimesheetRejectIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     sheet=db.scalar(select(Timesheet).where(Timesheet.id==sheet_id).with_for_update())
# #     if not sheet: fail(404,"NOT_FOUND","Timesheet introuvable.")
# #     if sheet.status!="SUBMITTED": fail(409,"INVALID_TIMESHEET_STATE","Seules les feuilles soumises peuvent être renvoyées.")
# #     sheet.status="RETURNED";sheet.manager_note=data.reason.strip()
# #     audit(db,user,"TIMESHEET_RETURNED",sheet.employee_code,f"Timesheet semaine {sheet.week_start.isoformat()} renvoyée : {sheet.manager_note}")
# #     db.commit();db.refresh(sheet);return _timesheet_out(sheet,db.get(Employee,sheet.employee_code))
# # @router.get("/me/timesheets/prefill/{week_start}")
# # def prefill_timesheet(week_start:date,user:User=Depends(employee),db:Session=Depends(get_db)):
# #     _require_employee(db,user.employee_code)
# #     if week_start.weekday()!=0: fail(400,"VALIDATION_ERROR","La semaine doit commencer un lundi.")
# #     end=week_start+timedelta(days=7)
# #     rows=db.scalars(select(Attendance).where(Attendance.employee_code==user.employee_code,Attendance.entry_time>=datetime.combine(week_start,time.min,tzinfo=TZ),Attendance.entry_time<datetime.combine(end,time.min,tzinfo=TZ)).order_by(Attendance.entry_time)).all()
# #     suggested=[{"hours":0.0,"note":""} for _ in range(7)]
# #     sources=[{"date":(week_start+timedelta(days=i)).isoformat(),"hours":0.0,"attendanceIds":[]} for i in range(7)]
# #     for attendance in rows:
# #         day=(attendance.entry_time.astimezone(TZ).date()-week_start).days
# #         if 0<=day<7:
# #             hours=round((attendance.worked_minutes or 0)/60,2)
# #             suggested[day]["hours"]=round(suggested[day]["hours"]+hours,2)
# #             sources[day]["hours"]=suggested[day]["hours"]
# #             sources[day]["attendanceIds"].append(str(attendance.id))
# #     sheet=db.scalar(select(Timesheet).where(Timesheet.employee_code==user.employee_code,Timesheet.week_start==week_start))
# #     return {"weekStart":week_start.isoformat(),"entries":suggested,"sources":sources,"submittedEntries":sheet.entries if sheet else [],"differences":[]}
# # @router.post("/admin/timesheets/{sheet_id}/unlock")
# # def unlock_timesheet(sheet_id:UUID,data:dict=Body(...),user:User=Depends(admin),db:Session=Depends(get_db)):
# #     sheet=db.scalar(select(Timesheet).where(Timesheet.id==sheet_id).with_for_update())
# #     if not sheet: fail(404,"NOT_FOUND","Timesheet introuvable.")
# #     reason=str(data.get("reason","")).strip()
# #     if not reason: fail(400,"VALIDATION_ERROR","Le motif de déverrouillage est obligatoire.")
# #     before={"status":sheet.status,"entries":sheet.entries}; sheet.status="RETURNED"; sheet.manager_note=reason
# #     audit(db,user,"TIMESHEET_UNLOCKED",sheet.employee_code,f"Unlock reason={reason}; before={before}; after={{'status':'RETURNED','entries':{sheet.entries}}}")
# #     db.commit();db.refresh(sheet);return _timesheet_out(sheet,db.get(Employee,sheet.employee_code))
# # @router.post('/payments',status_code=201)
# # def create_payment(data:PaymentIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from .store import lock_domain
# #     lock_domain(db,"salary",data.employeeCode)
# #     e=db.get(Employee,data.employeeCode)
# #     if not e:fail(404,"NOT_FOUND","Salarié introuvable.")
# #     db.scalar(select(Employee.employee_code).where(Employee.employee_code==data.employeeCode).with_for_update())
# #     if data.siteId and not db.get(Site,data.siteId): fail(404,"NOT_FOUND","Chantier introuvable.")
# #     if data.status=="PAYE":
# #         b=balance(db,data.employeeCode)
# #         if data.amount>b['due']:fail(422,"AMOUNT_EXCEEDS_DUE","Le montant dépasse le reste à payer.",{"due":b['due']})
# #     p=Payment(employee_code=data.employeeCode,amount=data.amount,note=data.note,payment_type=data.type,status=data.status,site_id=data.siteId,created_by=user.id);db.add(p);audit(db,user,"PAYMENT_CREATED",data.employeeCode,f"Paiement {data.amount} Ar; type={data.type}; statut={data.status}");db.commit();db.refresh(p);return payment_out(p,e)
# # def payment_out(p,e):return {"id":str(p.id),"employeeCode":p.employee_code,"employeeName":f"{e.first_name} {e.last_name}" if e else p.employee_code,"amount":p.amount,"note":p.note or "","date":p.created_at.astimezone(TZ).date().isoformat(),"createdAt":iso(p.created_at),"type":p.payment_type,"status":p.status,"siteId":str(p.site_id) if p.site_id else None}
# # @router.get('/payments')
# # def payments(employeeCode:str|None=None,from_:date|None=Query(None,alias="from"),to_:date|None=Query(None,alias="to"),type_:str|None=Query(None,alias="type"),status:str|None=None,siteId:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     code=employeeCode
# #     stmt=select(Payment).where(Payment.deleted_at.is_(None)).order_by(Payment.created_at.desc())
# #     if code:stmt=stmt.where(Payment.employee_code==code)
# #     if from_: stmt=stmt.where(func.date(Payment.created_at)>=from_)
# #     if to_: stmt=stmt.where(func.date(Payment.created_at)<=to_)
# #     if type_:stmt=stmt.where(Payment.payment_type==type_)
# #     if status:
# #         if status not in {"PAYE","EN_ATTENTE","ANNULE"}:fail(400,"VALIDATION_ERROR","Statut de paiement invalide.")
# #         stmt=stmt.where(Payment.status==status)
# #     if siteId:stmt=stmt.where(Payment.site_id==parse_uuid(siteId,"chantier"))
# #     return [payment_out(p,db.get(Employee,p.employee_code)) for p in db.scalars(stmt)]
# # @router.patch("/payments/{payment_id}")
# # def edit_payment(payment_id:UUID,data:PaymentPatch,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     p=db.scalar(select(Payment).where(Payment.id==payment_id).with_for_update())
# #     if not p or p.deleted_at is not None: fail(404,"NOT_FOUND","Paiement introuvable.")
# #     fields=data.model_fields_set
# #     before={"amount":p.amount,"note":p.note,"type":p.payment_type,"status":p.status,"siteId":str(p.site_id) if p.site_id else None}
# #     amount=data.amount if "amount" in fields else p.amount
# #     status=data.status if "status" in fields and data.status is not None else p.status
# #     if status=="PAYE":
# #         earned=int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==p.employee_code)) or 0)
# #         paid_other=int(db.scalar(select(func.coalesce(func.sum(Payment.amount),0)).where(Payment.employee_code==p.employee_code,Payment.deleted_at.is_(None),Payment.status=="PAYE",Payment.id!=p.id)) or 0)
# #         if amount>earned-paid_other:fail(422,"AMOUNT_EXCEEDS_DUE","Le montant dépasse le reste à payer.",{"due":max(0,earned-paid_other)})
# #     if "amount" in fields:p.amount=amount
# #     if "note" in fields:p.note=data.note
# #     if "type" in fields and data.type is not None:p.payment_type=data.type.strip()
# #     if "status" in fields and data.status is not None:p.status=data.status
# #     if "siteId" in fields:
# #         if data.siteId and not db.get(Site,data.siteId):fail(404,"NOT_FOUND","Chantier introuvable.")
# #         p.site_id=data.siteId
# #     after={"amount":p.amount,"note":p.note,"type":p.payment_type,"status":p.status,"siteId":str(p.site_id) if p.site_id else None}
# #     audit(db,user,"PAYMENT_UPDATED",p.employee_code,f"Paiement {p.id}: avant={before}; après={after}")
# #     db.commit();db.refresh(p);return payment_out(p,db.get(Employee,p.employee_code))
# # @router.delete('/payments/{payment_id}',status_code=204)
# # def soft_delete_payment(payment_id:str,data:dict=Body(...),user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from uuid import UUID
# #     from .models import Payment
# #     try: pid=UUID(payment_id)
# #     except ValueError: fail(404,"NOT_FOUND","Paiement introuvable.")
# #     payment=db.get(Payment,pid)
# #     if not payment or payment.deleted_at is not None: fail(404,"NOT_FOUND","Paiement introuvable.")
# #     reason=str(data.get("reason","")).strip()
# #     if not reason: fail(400,"VALIDATION_ERROR","Le motif de suppression est obligatoire.")
# #     payment.deleted_at=utcnow(); payment.deleted_by=user.id; payment.deletion_reason=reason
# #     audit(db,user,"PAYMENT_SOFT_DELETED",payment.employee_code,f"Paiement {payment.amount} Ar supprimé (soft delete). Motif: {reason}")
# #     db.commit()
# # @router.get('/payments/deleted')
# # def deleted_payments(employeeCode:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     stmt=select(Payment).where(Payment.deleted_at.is_not(None)).order_by(Payment.deleted_at.desc())
# #     if employeeCode: stmt=stmt.where(Payment.employee_code==employeeCode)
# #     result=[]
# #     for payment in db.scalars(stmt):
# #         item=payment_out(payment,db.get(Employee,payment.employee_code)); item.update(deletedAt=iso(payment.deleted_at),deletedBy=str(payment.deleted_by),deletionReason=payment.deletion_reason); result.append(item)
# #     return result
# # @router.get('/me/payments')
# # def my_payments(user:User=Depends(employee),db:Session=Depends(get_db)):
# #     stmt=select(Payment).where(Payment.employee_code==user.employee_code,Payment.deleted_at.is_(None)).order_by(Payment.created_at.desc())
# #     return [payment_out(p,db.get(Employee,p.employee_code)) for p in db.scalars(stmt)]
# # @router.get('/audit-logs')
# # def audit_logs(action:str|None=None,from_:str|None=Query(None,alias='from'),to_:str|None=Query(None,alias='to'),limit:int=Query(200,ge=1,le=1000),user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from .models import AuditLog
# #     stmt=select(AuditLog).order_by(AuditLog.created_at.desc()).limit(limit)
# #     if action:stmt=stmt.where(AuditLog.action==action)
# #     if from_:stmt=stmt.where(AuditLog.created_at>=datetime.fromisoformat(from_.replace('Z','+00:00')))
# #     if to_:stmt=stmt.where(AuditLog.created_at<=datetime.fromisoformat(to_.replace('Z','+00:00')))
# #     return [{"id":str(x.id),"createdAt":iso(x.created_at),"userLabel":x.user_label,"action":x.action,"targetId":x.target_id,"summary":x.summary} for x in db.scalars(stmt)]


# # from datetime import datetime, date, time, timedelta, timezone
# # from zoneinfo import ZoneInfo
# # from math import radians,sin,cos,asin,sqrt
# # from uuid import UUID
# # from fastapi import Body, APIRouter, Depends, Query
# # from fastapi.responses import Response
# # from pydantic import BaseModel, Field, field_validator
# # from sqlalchemy import select, func, and_, or_
# # from sqlalchemy.orm import Session, selectinload
# # from .core import get_db, current_user, admin, employee, fail, employee_payload, iso, audit, hash_password, settings
# # from .models import User, Employee, Workplace, EmployeeWorkplace, Attendance, AttendanceStatus, PunchSource, SalaryRecord, Payment, AppSettings, Role, Timesheet, utcnow
# # router=APIRouter(tags=["application"])
# # TZ=ZoneInfo(settings.timezone_name)

# # def auto_close_attendance_tick(db: Session, now: datetime | None = None) -> bool:
# #     """Clôture les pointages restés ouverts à 17 h, heure locale, du lundi au vendredi.

# #     La clôture utilise l'heure planifiée (pas l'heure tardive de reprise du serveur),
# #     ce qui évite de rémunérer par erreur la soirée ou le week-end après un oubli.
# #     """
# #     from .store import lock_domain, remove, emit_after_commit

# #     current = (now or utcnow()).astimezone(timezone.utc)
# #     lock_domain(db, "attendance-auto-close", "weekday-17")
# #     opened = db.scalars(
# #         select(Attendance).where(Attendance.status == AttendanceStatus.EN_COURS).with_for_update()
# #     ).all()
# #     changed = False
# #     for attendance in opened:
# #         local_entry = attendance.entry_time.astimezone(TZ)
# #         # Une session n'est jamais clôturée avant son propre jour ouvré à 17 h.
# #         cutoff_local = datetime.combine(local_entry.date(), time(17, 0), tzinfo=TZ)
# #         if local_entry.weekday() >= 5 or local_entry >= cutoff_local:
# #             continue
# #         cutoff_utc = cutoff_local.astimezone(timezone.utc)
# #         if current < cutoff_utc:
# #             continue
# #         minutes = worked_minutes_between(attendance.entry_time, cutoff_utc)
# #         workday = local_entry.date()
# #         amount = calculate_daily_salary(db, attendance.employee_code, workday, minutes)
# #         attendance.exit_time = cutoff_utc
# #         attendance.status = AttendanceStatus.TERMINEE
# #         attendance.worked_minutes = minutes
# #         attendance.daily_salary = amount
# #         # Le modèle ne possède pas encore de source AUTO dédiée; EMPLOYEE conserve
# #         # la compatibilité de l'énumération actuelle. La session est clôturée serveur.
# #         attendance.exit_source = PunchSource.EMPLOYEE
# #         cumulative = int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount), 0)).where(
# #             SalaryRecord.employee_code == attendance.employee_code
# #         )) or 0)
# #         db.add(SalaryRecord(
# #             attendance_id=attendance.id,
# #             employee_code=attendance.employee_code,
# #             date=workday,
# #             minutes=minutes,
# #             amount=amount,
# #             cumulative_salary=cumulative + amount,
# #         ))
# #         remove(db, "attendance_tracking", str(attendance.id))
# #         changed = True
# #     if changed:
# #         emit_after_commit(db, {"type": "attendance.updated"})
# #     return changed
# # class EmployeeCreate(BaseModel):
# #     employeeCode:str; firstName:str; lastName:str; email:str|None=None; phone:str|None=None; position:str|None=""; hireDate:date|None=None; address:str|None=None; baseDailySalary:int=Field(default=0,ge=0); contractType:str="JOURNALIER"; monthlySalary:int|None=Field(default=None,gt=0); departmentIds:list[str]=Field(min_length=1); password:str=Field(min_length=6)
# #     @field_validator("contractType")
# #     @classmethod
# #     def valid_contract(cls,v):
# #         if v not in {"JOURNALIER","CDI"}: raise ValueError("contractType doit être JOURNALIER ou CDI")
# #         return v
# # class EmployeePatch(BaseModel): firstName:str|None=None; lastName:str|None=None; email:str|None=None; phone:str|None=None; position:str|None=None; hireDate:date|None=None; address:str|None=None; baseDailySalary:int|None=Field(default=None,ge=0); contractType:str|None=None; monthlySalary:int|None=Field(default=None,gt=0); departmentIds:list[str]|None=None
# # class ActiveIn(BaseModel): active:bool
# # class PasswordUpdate(BaseModel): newPassword:str=Field(min_length=6)
# # class WorkplaceIn(BaseModel): name:str; latitude:float=Field(ge=-90,le=90); longitude:float=Field(ge=-180,le=180); radiusMeters:int=Field(default=100,ge=1,le=100000); geofencingEnabled:bool=True
# # class WorkplacePatch(BaseModel): name:str|None=None; latitude:float|None=Field(default=None,ge=-90,le=90); longitude:float|None=Field(default=None,ge=-180,le=180); radiusMeters:int|None=Field(default=None,ge=1,le=100000); geofencingEnabled:bool|None=None
# # class Location(BaseModel): latitude:float=Field(ge=-90,le=90); longitude:float=Field(ge=-180,le=180); altitude:float|None=None; accuracy:float=Field(default=0,ge=0); address:str|None=None
# # class ClockIn(BaseModel): workplaceId:UUID; location:Location
# # class ClockOut(BaseModel): location:Location
# # class AdminClockIn(BaseModel): employeeCode:str=Field(min_length=1,max_length=30); workplaceId:UUID
# # class AdminClockOut(BaseModel): exitTime:datetime|None=None
# # class PaymentIn(BaseModel): employeeCode:str; amount:int=Field(gt=0); note:str|None=None
# # class SettingsIn(BaseModel): dailySalary:int|None=Field(default=None,ge=0); normalWorkMinutes:int|None=Field(default=None,gt=0,le=1440); toleranceMinutes:int|None=Field(default=None,ge=0); normalEntryTime:str|None=None; presenceCheckEnabled:bool|None=None; presenceCheckIntervalMinutes:int|None=Field(default=None,ge=15,le=720); companyName:str|None=None; companyAddress:str|None=None; companyPhone:str|None=None; companyEmail:str|None=None; companyNif:str|None=None; companyStat:str|None=None; defaultTaxRate:float|None=Field(default=None,ge=0,le=100); documentFooter:str|None=None

# # def workplace_out(w): return {"id":str(w.id),"name":w.name,"latitude":float(w.latitude),"longitude":float(w.longitude),"radiusMeters":w.radius_meters,"geofencingEnabled":w.geofencing_enabled}
# # def haversine(lat1,lon1,lat2,lon2):
# #     r=6371000; a=radians(lat2-lat1); b=radians(lon2-lon1); h=sin(a/2)**2+cos(radians(lat1))*cos(radians(lat2))*sin(b/2)**2
# #     return 2*r*asin(sqrt(h))
# # def day_bounds(now=None):
# #     here=(now or utcnow()).astimezone(TZ); start=datetime.combine(here.date(),time.min,TZ).astimezone(timezone.utc); return here.date(),start,start+timedelta(days=1)
# # def worked_minutes_between(start: datetime, end: datetime) -> int:
# #     """Minutes écoulées moins le chevauchement avec la pause fixe 12:00–13:00 locale."""
# #     if start.tzinfo is None:
# #         start = start.replace(tzinfo=timezone.utc)
# #     if end.tzinfo is None:
# #         end = end.replace(tzinfo=timezone.utc)
# #     start_utc, end_utc = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
# #     elapsed = max(0, (end_utc - start_utc).total_seconds())
# #     cursor = start_utc.astimezone(TZ).date()
# #     last_day = end_utc.astimezone(TZ).date()
# #     lunch_seconds = 0
# #     while cursor <= last_day:
# #         if cursor.weekday() < 5:
# #             lunch_start = datetime.combine(cursor, time(12, 0), tzinfo=TZ).astimezone(timezone.utc)
# #             lunch_end = datetime.combine(cursor, time(13, 0), tzinfo=TZ).astimezone(timezone.utc)
# #             lunch_seconds += max(0, (min(end_utc, lunch_end) - max(start_utc, lunch_start)).total_seconds())
# #         cursor += timedelta(days=1)
# #     return max(0, round((elapsed - lunch_seconds) / 60))

# # def clamp_employee_exit_to_schedule(start: datetime, end: datetime) -> datetime:
# #     """Pour une sortie tardive, ne jamais compter après 17 h le jour ouvré de l'entrée."""
# #     local_start = start.astimezone(TZ)
# #     local_end = end.astimezone(TZ)
# #     cutoff = datetime.combine(local_start.date(), time(17, 0), tzinfo=TZ)
# #     if local_start.weekday() < 5 and local_start < cutoff and local_end >= cutoff:
# #         return cutoff.astimezone(timezone.utc)
# #     return end
# # def gps(w,loc):
# #     distance=round(haversine(float(w.latitude),float(w.longitude),loc.latitude,loc.longitude),1); within=distance<=w.radius_meters
# #     return {"employeeLatitude":loc.latitude,"employeeLongitude":loc.longitude,"departmentLatitude":float(w.latitude),"departmentLongitude":float(w.longitude),"withinRadius":within,"distance":distance,"radiusMeters":w.radius_meters}
# # def att_out(a,db,with_names=False):
# #     emp=db.get(Employee,a.employee_code); w=db.get(Workplace,a.workplace_id) if a.workplace_id else None
# #     from .store import rows
# #     site=next((x for x in rows(db,"sites") if x.get("id")==str(a.site_id)),None) if a.site_id else None
# #     result={"id":str(a.id),"employeeCode":a.employee_code,"workDate":a.entry_time.astimezone(TZ).date().isoformat(),"workplaceId":str(a.workplace_id) if a.workplace_id else None,"departmentName":a.department_name,"siteId":str(a.site_id) if a.site_id else None,"status":a.status.value,"entryTime":iso(a.entry_time),"exitTime":iso(a.exit_time),"workedMinutes":a.worked_minutes,"dailySalary":a.daily_salary,"entrySource":a.entry_source.value,"exitSource":a.exit_source.value if a.exit_source else None,"entryLocation":a.entry_location,"exitLocation":a.exit_location,"entryGpsCheck":a.entry_gps_check,"exitGpsCheck":a.exit_gps_check}
# #     if with_names: result.update(employeeName=f"{emp.first_name} {emp.last_name}" if emp else "",siteName=site.get("name") if site else None)
# #     return result
# # def balance(db,code):
# #     earned=db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==code)) or 0
# #     paid=db.scalar(select(func.coalesce(func.sum(Payment.amount),0)).where(Payment.employee_code==code,Payment.deleted_at.is_(None))) or 0
# #     return {"earned":int(earned),"paid":int(paid),"due":int(earned-paid)}
# # def ensure_employee_access(user,code):
# #     if user.role==Role.employee and user.employee_code!=code: fail(403,"FORBIDDEN","Accès réservé à vos données.")

# # def parse_uuid(value,label="identifiant"):
# #     try:return UUID(str(value))
# #     except (ValueError,TypeError,AttributeError):fail(400,"VALIDATION_ERROR",f"Le {label} est invalide.")

# # def check_workplace(db,code,wid):
# #     try: parsed=UUID(str(wid))
# #     except (ValueError,TypeError,AttributeError): fail(400,"VALIDATION_ERROR","Identifiant du lieu invalide.")
# #     w=db.get(Workplace,parsed)
# #     if not w: fail(404,"NOT_FOUND","Lieu de travail introuvable.")
# #     if not db.get(Employee,code) or not any(str(x.id)==str(w.id) for x in db.get(Employee,code).workplaces): fail(422,"DEPARTMENT_NOT_ALLOWED","Vous n'êtes pas autorisé à pointer sur ce lieu.")
# #     return w

# # def calculate_daily_salary(db,code,work_date,minutes):
# #     e=db.get(Employee,code); st=work_date
# #     prev=db.scalars(select(SalaryRecord.minutes).where(SalaryRecord.employee_code==code,SalaryRecord.date==st)).all(); all_minutes=sum(prev)+minutes
# #     cfg=db.get(AppSettings,1); normal=cfg.normal_work_minutes if cfg else 480
# #     from math import floor
# #     total=floor(e.base_daily_salary*min(all_minutes,normal)/normal+0.5) if normal else 0
# #     previously=sum(db.scalars(select(SalaryRecord.amount).where(SalaryRecord.employee_code==code,SalaryRecord.date==st)).all())
# #     return max(0,total-previously)

# # @router.get('/employees')
# # def employees(active:bool|None=None,q:str|None=None,departmentId:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     stmt=select(Employee).options(selectinload(Employee.workplaces)).order_by(Employee.last_name,Employee.first_name)
# #     if active is not None: stmt=stmt.where(Employee.active==active)
# #     if q: stmt=stmt.where((Employee.first_name.ilike(f"%{q}%"))|(Employee.last_name.ilike(f"%{q}%"))|(Employee.employee_code.ilike(f"%{q}%")))
# #     if departmentId: stmt=stmt.join(Employee.workplaces).where(Workplace.id==parse_uuid(departmentId,"lieu de travail"))
# #     return [employee_payload(e,db) for e in db.scalars(stmt).unique()]
# # @router.get('/employees/{code}')
# # def get_employee(code:str,user:User=Depends(current_user),db:Session=Depends(get_db)):
# #     ensure_employee_access(user,code); e=db.scalar(select(Employee).options(selectinload(Employee.workplaces)).where(Employee.employee_code==code))
# #     if not e: fail(404,"NOT_FOUND","Salarié introuvable.")
# #     return employee_payload(e,db)
# # @router.get('/me/employee')
# # def my_employee(user:User=Depends(employee),db:Session=Depends(get_db)): return get_employee(user.employee_code,user,db)
# # @router.post('/employees',status_code=201)
# # def create_employee(data:EmployeeCreate,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     code=data.employeeCode.strip()
# #     if not code or len(code)>30: fail(400,"VALIDATION_ERROR","L'identifiant salarié est obligatoire et limité à 30 caractères.")
# #     if not data.firstName.strip() or not data.lastName.strip(): fail(400,"VALIDATION_ERROR","Le prénom et le nom sont obligatoires.")
# #     if db.scalar(select(Employee.employee_code).where(func.lower(Employee.employee_code)==code.lower())): fail(409,"EMPLOYEE_CODE_TAKEN","Cet identifiant est déjà utilisé par un autre salarié.")
# #     ws=[]
# #     for wid in data.departmentIds:
# #         w=db.get(Workplace,parse_uuid(wid,"lieu de travail"))
# #         if not w: fail(400,"VALIDATION_ERROR","Un lieu de travail est invalide.")
# #         ws.append(w)
# #     email=data.email.strip().lower() if data.email and data.email.strip() else None
# #     if email and db.scalar(select(User.id).where(func.lower(User.email)==email)): fail(409,"EMAIL_TAKEN","Cette adresse e-mail est déjà utilisée.")
# #     if data.contractType=="CDI" and not data.monthlySalary: fail(400,"VALIDATION_ERROR","Le salaire mensuel est obligatoire pour un contrat CDI.")
# #     e=Employee(employee_code=code,first_name=data.firstName.strip(),last_name=data.lastName.strip(),email=email,phone=data.phone,position=data.position or "",hire_date=data.hireDate,address=data.address,base_daily_salary=data.baseDailySalary,contract_type=data.contractType,monthly_salary=data.monthlySalary,workplaces=ws)
# #     db.add(e); db.flush(); db.add(User(role=Role.employee,employee_code=code,email=email,password_hash=hash_password(data.password))); audit(db,user,"EMPLOYEE_CREATED",code,f"Salarié {e.first_name} {e.last_name} ({code}) créé"); db.commit(); return employee_payload(e,db)
# # @router.patch('/employees/{code}')
# # def patch_employee(code:str,data:EmployeePatch,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from .store import lock_domain
# #     lock_domain(db,"employees",code)
# #     e=db.get(Employee,code)
# #     if not e: fail(404,"NOT_FOUND","Salarié introuvable.")
# #     account=db.scalar(select(User).where(User.employee_code==code))
# #     fields=data.model_fields_set
# #     for field,key in [("firstName","first_name"),("lastName","last_name"),("email","email"),("phone","phone"),("position","position"),("hireDate","hire_date"),("address","address"),("baseDailySalary","base_daily_salary"),("contractType","contract_type"),("monthlySalary","monthly_salary")]:
# #         if field in fields:
# #             v=getattr(data,field)
# #             if field in ("firstName","lastName") and (v is None or not v.strip()): fail(400,"VALIDATION_ERROR","Le prénom et le nom ne peuvent pas être vides.")
# #             if field=="baseDailySalary" and v is None: fail(400,"VALIDATION_ERROR","Le salaire journalier ne peut pas être nul.")
# #             if field=="email":
# #                 email=v.strip().lower() if v and v.strip() else None
# #                 if email and db.scalar(select(User.id).where(func.lower(User.email)==email,User.id!=account.id if account else True)): fail(409,"EMAIL_TAKEN","Cette adresse e-mail est déjà utilisée.")
# #                 e.email=email
# #                 if account: account.email=email
# #             else: setattr(e,key,v.strip() if field in ("firstName","lastName") else (v or "" if field=="position" else v))
# #     if "contractType" in fields and data.contractType not in {"JOURNALIER","CDI"}: fail(400,"VALIDATION_ERROR","Le type de contrat doit être JOURNALIER ou CDI.")
# #     if e.contract_type=="CDI" and not e.monthly_salary: fail(400,"VALIDATION_ERROR","Le salaire mensuel est obligatoire pour un contrat CDI.")
# #     if "departmentIds" in fields:
# #         if data.departmentIds is None: fail(400,"VALIDATION_ERROR","Au moins un lieu de travail est requis.")
# #         if not data.departmentIds: fail(400,"VALIDATION_ERROR","Au moins un lieu de travail est requis.")
# #         selected=[db.get(Workplace,parse_uuid(i,"lieu de travail")) for i in data.departmentIds]
# #         if any(w is None for w in selected): fail(400,"VALIDATION_ERROR","Un lieu de travail est invalide.")
# #         e.workplaces=selected
# #     audit(db,user,"EMPLOYEE_UPDATED",code,"Fiche salarié modifiée");db.commit();return employee_payload(e,db)
# # @router.patch('/employees/{code}/active',status_code=204)
# # def active_employee(code:str,data:ActiveIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from .store import lock_domain
# #     lock_domain(db,"employees",code)
# #     e=db.get(Employee,code); u=db.scalar(select(User).where(User.employee_code==code))
# #     if not e or not u:fail(404,"NOT_FOUND","Salarié introuvable.")
# #     e.active=data.active;u.active=data.active;u.token_version+=1
# #     if not data.active: db.execute(__import__('sqlalchemy').update(__import__('app.models',fromlist=['RefreshToken']).RefreshToken).where(__import__('app.models',fromlist=['RefreshToken']).RefreshToken.user_id==u.id).values(revoked_at=utcnow()))
# #     audit(db,user,"EMPLOYEE_ENABLED" if data.active else "EMPLOYEE_DISABLED",code,"Statut du salarié modifié");uid=str(u.id);db.commit()
# #     if not data.active:
# #         from .store import emit_after_commit
# #         emit_after_commit(db,{"type":"session.revoked"},{uid})
# # @router.put('/employees/{code}/password',status_code=204)
# # def employee_password(code:str,data:PasswordUpdate,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from .store import lock_domain
# #     lock_domain(db,"employees",code)
# #     u=db.scalar(select(User).where(User.employee_code==code))
# #     if not u:fail(404,"NOT_FOUND","Salarié introuvable.")
# #     u.password_hash=hash_password(data.newPassword);u.token_version+=1
# #     from .models import RefreshToken
# #     db.execute(__import__('sqlalchemy').update(RefreshToken).where(RefreshToken.user_id==u.id).values(revoked_at=utcnow()))
# #     audit(db,user,"EMPLOYEE_PASSWORD_CHANGED",code,"Mot de passe de salarié modifié");uid=str(u.id);db.commit()
# #     from .store import emit_after_commit
# #     emit_after_commit(db,{"type":"session.revoked"},{uid})
# # @router.delete('/employees/{code}',status_code=204)
# # def delete_employee(code:str,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from .store import lock_domain
# #     lock_domain(db,"employees",code)
# #     e=db.get(Employee,code)
# #     if not e:fail(404,"NOT_FOUND","Salarié introuvable.")
# #     if db.scalar(select(Attendance.id).where(Attendance.employee_code==code).limit(1)) or db.scalar(select(Payment.id).where(Payment.employee_code==code).limit(1)):fail(409,"HAS_HISTORY","Ce salarié possède un historique. Désactivez-le plutôt.")
# #     u=db.scalar(select(User).where(User.employee_code==code))
# #     if u:
# #         from .store import rows,save,remove
# #         uid=str(u.id)
# #         for chat in rows(db,"chats"):
# #             if chat.get("directUserId")==uid:
# #                 chat_id=str(chat.get("id"))
# #                 for m in rows(db,"messages"):
# #                     if m.get("chatId")==chat_id: remove(db,"messages",str(m.get("id")))
# #                 for r in rows(db,"reads"):
# #                     if r.get("chatId")==chat_id: remove(db,"reads",f"{chat_id}:{r.get('userId')}")
# #                 remove(db,"chats",chat_id)
# #             elif uid in chat.get("memberIds",[]):
# #                 chat["memberIds"]=[x for x in chat.get("memberIds",[]) if x!=uid];save(db,"chats",chat,str(chat["id"]))
# #         for domain in ("site_members","leaves","attendance_tracking"):
# #             for item in rows(db,domain):
# #                 if item.get("employeeCode")==code or (domain=="attendance_tracking" and item.get("employeeCode")==code):remove(db,domain,str(item.get("id") or item.get("attendanceId")))
# #     else: uid=None
# #     audit(db,user,"EMPLOYEE_DELETED",code,f"Salarié {e.first_name} {e.last_name} ({code}) supprimé");db.delete(e);db.commit()
# #     if uid:
# #         from .store import emit_after_commit
# #         emit_after_commit(db,{"type":"session.revoked"},{uid})
# # @router.get('/employees/{code}/balance')
# # def employee_balance(code:str,user:User=Depends(current_user),db:Session=Depends(get_db)):ensure_employee_access(user,code);return balance(db,code)
# # @router.get('/me/balance')
# # def my_balance(user:User=Depends(employee),db:Session=Depends(get_db)):return balance(db,user.employee_code)

# # @router.get('/workplaces')
# # def workplaces(user:User=Depends(current_user),db:Session=Depends(get_db)):
# #     stmt=select(Workplace).order_by(Workplace.name)
# #     if user.role==Role.employee:
# #         employee_row=db.get(Employee,user.employee_code)
# #         if not employee_row:return []
# #         return [workplace_out(w) for w in employee_row.workplaces]
# #     return [workplace_out(w) for w in db.scalars(stmt)]
# # @router.post('/workplaces',status_code=201)
# # def create_workplace(data:WorkplaceIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     w=Workplace(name=data.name,latitude=data.latitude,longitude=data.longitude,radius_meters=data.radiusMeters,geofencing_enabled=data.geofencingEnabled);db.add(w);db.flush();audit(db,user,"WORKPLACE_CREATED",w.id,w.name);db.commit();return workplace_out(w)
# # @router.patch('/workplaces/{wid}')
# # def update_workplace(wid:str,data:WorkplacePatch,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from .store import lock_domain
# #     lock_domain(db,"workplaces",wid)
# #     w=db.get(Workplace,parse_uuid(wid,"lieu de travail"));
# #     if not w:fail(404,"NOT_FOUND","Lieu de travail introuvable.")
# #     for src,dst in [("name","name"),("latitude","latitude"),("longitude","longitude"),("radiusMeters","radius_meters"),("geofencingEnabled","geofencing_enabled")]:
# #         if src in data.model_fields_set:
# #             value=getattr(data,src)
# #             if value is None: fail(400,"VALIDATION_ERROR",f"Le champ {src} ne peut pas être nul.")
# #             if src=="name" and not value.strip(): fail(400,"VALIDATION_ERROR","Le nom du lieu est obligatoire.")
# #             setattr(w,dst,value.strip() if src=="name" else value)
# #     audit(db,user,"WORKPLACE_UPDATED",w.id,w.name);db.commit();return workplace_out(w)
# # @router.delete('/workplaces/{wid}',status_code=204)
# # def delete_workplace(wid:str,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from .store import lock_domain,rows,save
# #     lock_domain(db,"workplaces",wid)
# #     w=db.get(Workplace,parse_uuid(wid,"lieu de travail"));
# #     if not w:fail(404,"NOT_FOUND","Lieu de travail introuvable.")
# #     for site in rows(db,"sites"):
# #         if site.get("workplaceId")==str(w.id): site["workplaceId"]=None;save(db,"sites",site,str(site["id"]))
# #     audit(db,user,"WORKPLACE_DELETED",w.id,w.name);db.delete(w);db.commit()
# # @router.get('/settings')
# # def get_settings(user:User=Depends(current_user),db:Session=Depends(get_db)):
# #     s=db.get(AppSettings,1)
# #     if not s:return {"dailySalary":20000,"normalWorkMinutes":480,"toleranceMinutes":10,"normalEntryTime":"08:00","presenceCheckEnabled":True,"presenceCheckIntervalMinutes":60,"companyName":"","companyAddress":"","companyPhone":"","companyEmail":"","companyNif":"","companyStat":"","defaultTaxRate":0,"documentFooter":""}
# #     return settings_out(s)
# # def settings_out(s):return {"dailySalary":s.daily_salary,"normalWorkMinutes":s.normal_work_minutes,"toleranceMinutes":s.tolerance_minutes,"normalEntryTime":s.normal_entry_time,"presenceCheckEnabled":s.presence_check_enabled,"presenceCheckIntervalMinutes":s.presence_check_interval_minutes,"companyName":s.company_name or "","companyAddress":s.company_address or "","companyPhone":s.company_phone or "","companyEmail":s.company_email or "","companyNif":s.company_nif or "","companyStat":s.company_stat or "","defaultTaxRate":float(s.default_tax_rate or 0),"documentFooter":s.document_footer or ""}
# # @router.put('/settings')
# # def put_settings(data:SettingsIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     s=db.get(AppSettings,1) or AppSettings(id=1);db.add(s)
# #     for a,b in [("dailySalary","daily_salary"),("normalWorkMinutes","normal_work_minutes"),("toleranceMinutes","tolerance_minutes"),("normalEntryTime","normal_entry_time"),("presenceCheckEnabled","presence_check_enabled"),("presenceCheckIntervalMinutes","presence_check_interval_minutes"),("companyName","company_name"),("companyAddress","company_address"),("companyPhone","company_phone"),("companyEmail","company_email"),("companyNif","company_nif"),("companyStat","company_stat"),("defaultTaxRate","default_tax_rate"),("documentFooter","document_footer")]:
# #         if a in data.model_fields_set:
# #             value=getattr(data,a)
# #             if value is None and not (a.startswith("company") or a=="documentFooter"):
# #                 fail(400,"VALIDATION_ERROR",f"Le champ {a} ne peut pas être nul.")
# #             if a=="normalEntryTime" and value is not None:
# #                 try: datetime.strptime(value,"%H:%M")
# #                 except ValueError: fail(400,"VALIDATION_ERROR","Heure d'entrée invalide (HH:mm).")
# #             if a.startswith("company") or a=="documentFooter": value=value or ""
# #             setattr(s,b,value)
# #     audit(db,user,"SETTINGS_UPDATED",1,"Paramètres modifiés");db.commit();return settings_out(s)

# # @router.post('/attendance/clock-in')
# # def clock_in(data:ClockIn,user:User=Depends(employee),db:Session=Depends(get_db)):
# #     code=user.employee_code
# #     emp=db.get(Employee,code)
# #     if emp and emp.contract_type=="CDI": fail(403,"CONTRACT_USES_TIMESHEET","Le contrat CDI utilise le Timesheet hebdomadaire, pas le pointage direct.")
# #     from .store import lock_domain
# #     lock_domain(db,"attendance",code)
# #     if db.scalar(select(Attendance.id).where(Attendance.employee_code==code,Attendance.status==AttendanceStatus.EN_COURS)):fail(409,"ALREADY_CLOCKED_IN","Vous avez déjà un pointage en cours.")
# #     w=check_workplace(db,code,data.workplaceId);check=gps(w,data.location)
# #     if w.geofencing_enabled and not check['withinRadius']:fail(422,"GPS_OUT_OF_RANGE","Pointage refusé — vous êtes en dehors du rayon autorisé.",{"distance":check['distance'],"radiusMeters":w.radius_meters})
# #     at=Attendance(employee_code=code,workplace_id=w.id,department_name=w.name,status=AttendanceStatus.EN_COURS,entry_time=utcnow(),entry_source=PunchSource.EMPLOYEE,entry_location=data.location.model_dump(),entry_gps_check=check)
# #     from .sites_api import _effective_site_id
# #     site_id=_effective_site_id(db,w.id,at.entry_time,None)
# #     if site_id:
# #         try: at.site_id=UUID(site_id)
# #         except (ValueError,TypeError): pass
# #     db.add(at);db.commit();db.refresh(at)
# #     from .store import emit_after_commit
# #     emit_after_commit(db,{"type":"attendance.updated"})
# #     return {"attendance":att_out(at,db),"gpsCheck":check}
# # @router.post('/attendance/clock-out')
# # def clock_out(data:ClockOut,user:User=Depends(employee),db:Session=Depends(get_db)):
# #     from .store import lock_domain
# #     lock_domain(db,"attendance",user.employee_code)
# #     at=db.scalar(select(Attendance).where(Attendance.employee_code==user.employee_code,Attendance.status==AttendanceStatus.EN_COURS).with_for_update())
# #     if not at:fail(409,"NO_OPEN_SESSION","Aucun pointage en cours.")
# #     w=db.get(Workplace,at.workplace_id) if at.workplace_id else None; check=gps(w,data.location) if w else {"withinRadius":True,"distance":0,"radiusMeters":0,"location":data.location.model_dump()}
# #     now=clamp_employee_exit_to_schedule(at.entry_time,utcnow());mins=worked_minutes_between(at.entry_time,now);workday=at.entry_time.astimezone(TZ).date();amount=calculate_daily_salary(db,user.employee_code,workday,mins)
# #     at.exit_time=now;at.status=AttendanceStatus.TERMINEE;at.worked_minutes=mins;at.daily_salary=amount;at.exit_source=PunchSource.EMPLOYEE;at.exit_location=data.location.model_dump();at.exit_gps_check=check
# #     prev=int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==user.employee_code)) or 0);db.add(SalaryRecord(attendance_id=at.id,employee_code=user.employee_code,date=workday,minutes=mins,amount=amount,cumulative_salary=prev+amount))
# #     from .store import emit_after_commit, remove
# #     remove(db,"attendance_tracking",str(at.id))
# #     db.commit()
# #     emit_after_commit(db,{"type":"attendance.updated"})
# #     return {"workedMinutes":mins,"dailySalary":amount,"gpsCheck":check}
# # @router.get('/me/attendance/today')
# # def today_att(user:User=Depends(employee),db:Session=Depends(get_db)):
# #     d,start,end=day_bounds()
# #     rows=db.scalars(select(Attendance).where(
# #         Attendance.employee_code==user.employee_code,
# #         or_(and_(Attendance.entry_time>=start,Attendance.entry_time<end), Attendance.status==AttendanceStatus.EN_COURS)
# #     ).order_by(Attendance.entry_time)).all()
# #     return [att_out(a,db) for a in rows]
# # @router.get('/me/attendance')
# # def my_att(limit:int=Query(60,ge=1,le=300),user:User=Depends(employee),db:Session=Depends(get_db)):
# #     rows=db.scalars(select(Attendance).where(Attendance.employee_code==user.employee_code).order_by(Attendance.entry_time.desc()).limit(limit)).all();return [att_out(a,db) for a in rows]
# # @router.get('/attendance')
# # def list_att(date_:str|None=Query(None,alias='date'),from_:str|None=Query(None,alias='from'),to_:str|None=Query(None,alias='to'),employeeCode:str|None=None,siteId:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     stmt=select(Attendance).order_by(Attendance.entry_time.desc())
# #     def valid_day(v,label):
# #         try:return date.fromisoformat(v)
# #         except (ValueError,TypeError):fail(400,"VALIDATION_ERROR",f"La date {label} est invalide.")
# #     if date_:
# #         target=valid_day(date_,"date"); ds=datetime.combine(target,time.min,TZ).astimezone(timezone.utc); de=ds+timedelta(days=1);stmt=stmt.where(Attendance.entry_time>=ds,Attendance.entry_time<de)
# #     if from_:
# #         target=valid_day(from_,"from"); ds=datetime.combine(target,time.min,TZ).astimezone(timezone.utc);stmt=stmt.where(Attendance.entry_time>=ds)
# #     if to_:
# #         target=valid_day(to_,"to"); de=datetime.combine(target+timedelta(days=1),time.min,TZ).astimezone(timezone.utc);stmt=stmt.where(Attendance.entry_time<de)
# #     if employeeCode:stmt=stmt.where(Attendance.employee_code==employeeCode)
# #     if siteId:
# #         try: site_uuid=UUID(siteId)
# #         except (ValueError,TypeError):fail(400,"VALIDATION_ERROR","Identifiant chantier invalide.")
# #         stmt=stmt.where(Attendance.site_id==site_uuid)
# #     return [att_out(a,db,True) for a in db.scalars(stmt.order_by(None).order_by(Attendance.entry_time.asc()))]
# # @router.post('/admin/attendance/clock-in')
# # def admin_clock_in(data:AdminClockIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     code=data.employeeCode.strip(); emp=db.get(Employee,code)
# #     if not emp:fail(404,"NOT_FOUND","Salarié introuvable.")
# #     if emp.contract_type=="CDI": fail(403,"CONTRACT_USES_TIMESHEET","Le contrat CDI utilise le Timesheet hebdomadaire, pas le pointage direct.")
# #     if not emp.active:fail(422,"ACCOUNT_DISABLED","Ce salarié est désactivé.")
# #     from .store import lock_domain
# #     lock_domain(db,"attendance",code)
# #     w=db.get(Workplace,data.workplaceId)
# #     if not w:fail(404,"NOT_FOUND","Lieu de travail introuvable.")
# #     if db.scalar(select(Attendance.id).where(Attendance.employee_code==code,Attendance.status==AttendanceStatus.EN_COURS)):fail(409,"ALREADY_CLOCKED_IN","Ce salarié a déjà un pointage en cours.")
# #     a=Attendance(employee_code=code,workplace_id=w.id,department_name=w.name,entry_time=utcnow(),entry_source=PunchSource.ADMIN)
# #     from .store import emit_after_commit
# #     from .sites_api import _effective_site_id
# #     site_id=_effective_site_id(db,w.id,a.entry_time,None)
# #     if site_id:
# #         try:a.site_id=UUID(site_id)
# #         except (ValueError,TypeError):pass
# #     db.add(a);db.flush();audit(db,user,"ATTENDANCE_CREATED",a.id,f"Pointage démarré à distance pour {emp.first_name} {emp.last_name} ({w.name})");attendance_id=str(a.id);db.commit();emit_after_commit(db,{"type":"attendance.updated"});return {"id":attendance_id}
# # @router.post('/admin/attendance/{aid}/clock-out')
# # def admin_clock_out(aid:UUID,data:AdminClockOut,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     a=db.get(Attendance,aid);
# #     if not a:fail(404,"NOT_FOUND","Pointage introuvable.")
# #     from .store import lock_domain
# #     lock_domain(db,"attendance",a.employee_code)
# #     a=db.scalar(select(Attendance).where(Attendance.id==aid).with_for_update())
# #     if a.status!=AttendanceStatus.EN_COURS:fail(409,"ALREADY_FINISHED","Ce pointage est déjà terminé.")
# #     exit_time=data.exitTime or utcnow()
# #     if exit_time.tzinfo is None: exit_time=exit_time.replace(tzinfo=TZ)
# #     if exit_time<a.entry_time or exit_time>utcnow():fail(400,"VALIDATION_ERROR","Heure de sortie invalide.")
# #     mins=worked_minutes_between(a.entry_time,exit_time);d=a.entry_time.astimezone(TZ).date();amount=calculate_daily_salary(db,a.employee_code,d,mins);a.exit_time=exit_time;a.status=AttendanceStatus.TERMINEE;a.worked_minutes=mins;a.daily_salary=amount;a.exit_source=PunchSource.ADMIN
# #     prev=int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==a.employee_code)) or 0);db.add(SalaryRecord(attendance_id=a.id,employee_code=a.employee_code,date=d,minutes=mins,amount=amount,cumulative_salary=prev+amount));audit(db,user,"ATTENDANCE_UPDATED",a.id,"Pointage arrêté à distance")
# #     from .store import emit_after_commit, remove
# #     remove(db,"attendance_tracking",str(a.id))
# #     db.commit()
# #     emit_after_commit(db,{"type":"attendance.updated"})
# #     return {"workedMinutes":mins,"dailySalary":amount}
# # @router.get('/me/salary')
# # def my_salary(user:User=Depends(employee),db:Session=Depends(get_db)):
# #     rows=db.scalars(select(SalaryRecord).where(SalaryRecord.employee_code==user.employee_code).order_by(SalaryRecord.created_at.desc())).all();bal=balance(db,user.employee_code);return {"records":[{"id":str(r.id),"employeeCode":r.employee_code,"attendanceId":str(r.attendance_id),"workDate":r.date.isoformat(),"workedMinutes":r.minutes,"dailySalary":r.amount,"cumulativeSalary":r.cumulative_salary,"createdAt":iso(r.created_at)} for r in rows],**bal,"totalMinutes":sum(r.minutes for r in rows)}
# # @router.get('/salary/summary')
# # def salary_summary(user:User=Depends(admin),db:Session=Depends(get_db)):
# #     result=[]; totals={"earned":0,"paid":0,"due":0}
# #     for e in db.scalars(select(Employee).order_by(Employee.last_name,Employee.first_name)):
# #         b=balance(db,e.employee_code);result.append({"employee":employee_payload(e,db),**b});
# #         for k in totals:totals[k]+=b[k]
# #     return {"rows":result,"totals":totals}
# # class TimesheetEntryIn(BaseModel):
# #     hours:float=Field(ge=0,le=24)
# #     note:str|None=Field(default=None,max_length=500)
# # class TimesheetSaveIn(BaseModel): entries:list[TimesheetEntryIn]=Field(min_length=7,max_length=7)
# # class TimesheetRejectIn(BaseModel): reason:str=Field(min_length=3,max_length=1000)
# # def _timesheet_out(sheet, employee_row=None):
# #     return {"id":str(sheet.id),"employeeCode":sheet.employee_code,"employeeName":f"{employee_row.first_name} {employee_row.last_name}" if employee_row else None,"weekStart":sheet.week_start.isoformat(),"entries":sheet.entries,"status":sheet.status,"submittedAt":iso(sheet.submitted_at),"approvedAt":iso(sheet.approved_at),"approvedBy":str(sheet.approved_by) if sheet.approved_by else None,"managerNote":sheet.manager_note,"totalHours":sum(float(e.get("hours",0)) for e in sheet.entries)}
# # def _require_cdi(db, code):
# #     emp=db.get(Employee,code)
# #     if not emp: fail(404,"NOT_FOUND","Salarié introuvable.")
# #     if emp.contract_type!="CDI": fail(403,"CONTRACT_USES_CLOCKING","Les salariés journaliers utilisent le pointage direct, pas les Timesheets.")
# #     return emp
# # @router.get('/me/timesheets')
# # def my_timesheets(user:User=Depends(employee),db:Session=Depends(get_db)):
# #     _require_cdi(db,user.employee_code)
# #     sheets=db.scalars(select(Timesheet).where(Timesheet.employee_code==user.employee_code).order_by(Timesheet.week_start.desc()).limit(52)).all()
# #     return [_timesheet_out(x) for x in sheets]
# # @router.put('/me/timesheets/{week_start}')
# # def save_my_timesheet(week_start:date,data:TimesheetSaveIn,user:User=Depends(employee),db:Session=Depends(get_db)):
# #     _require_cdi(db,user.employee_code)
# #     if week_start.weekday()!=0: fail(400,"VALIDATION_ERROR","La semaine doit commencer un lundi.")
# #     from .store import lock_domain
# #     lock_domain(db,"timesheet",f"{user.employee_code}:{week_start.isoformat()}")
# #     sheet=db.scalar(select(Timesheet).where(Timesheet.employee_code==user.employee_code,Timesheet.week_start==week_start).with_for_update())
# #     if sheet and sheet.status not in {"DRAFT","RETURNED"}: fail(409,"TIMESHEET_LOCKED","Une feuille soumise ou approuvée ne peut plus être modifiée.")
# #     entries=[{"hours":float(e.hours),"note":(e.note or "").strip()} for e in data.entries]
# #     if not sheet: sheet=Timesheet(employee_code=user.employee_code,week_start=week_start,entries=entries,status="DRAFT");db.add(sheet)
# #     else: sheet.entries=entries;sheet.status="DRAFT";sheet.manager_note=None
# #     db.commit();db.refresh(sheet);return _timesheet_out(sheet)
# # @router.post('/me/timesheets/{week_start}/submit')
# # def submit_my_timesheet(week_start:date,user:User=Depends(employee),db:Session=Depends(get_db)):
# #     _require_cdi(db,user.employee_code)
# #     sheet=db.scalar(select(Timesheet).where(Timesheet.employee_code==user.employee_code,Timesheet.week_start==week_start).with_for_update())
# #     if not sheet: fail(404,"NOT_FOUND","Enregistrez d’abord votre feuille de temps.")
# #     if sheet.status not in {"DRAFT","RETURNED"}: fail(409,"TIMESHEET_LOCKED","Cette feuille a déjà été soumise.")
# #     if sum(float(e.get("hours",0)) for e in sheet.entries)<=0: fail(400,"VALIDATION_ERROR","Saisissez au moins une heure avant de soumettre.")
# #     sheet.status="SUBMITTED";sheet.submitted_at=utcnow();sheet.manager_note=None;db.commit();db.refresh(sheet);return _timesheet_out(sheet)
# # @router.get('/admin/timesheets')
# # def list_timesheets(status:str="SUBMITTED",user:User=Depends(admin),db:Session=Depends(get_db)):
# #     if status not in {"DRAFT","SUBMITTED","RETURNED","APPROVED","ALL"}: fail(400,"VALIDATION_ERROR","Filtre de statut invalide.")
# #     stmt=select(Timesheet).order_by(Timesheet.week_start.desc(),Timesheet.submitted_at.asc())
# #     if status!="ALL": stmt=stmt.where(Timesheet.status==status)
# #     result=[]
# #     for sh in db.scalars(stmt.limit(500)):
# #         result.append(_timesheet_out(sh,db.get(Employee,sh.employee_code)))
# #     return result
# # @router.post('/admin/timesheets/{sheet_id}/approve')
# # def approve_timesheet(sheet_id:UUID,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     sheet=db.scalar(select(Timesheet).where(Timesheet.id==sheet_id).with_for_update())
# #     if not sheet: fail(404,"NOT_FOUND","Timesheet introuvable.")
# #     if sheet.status!="SUBMITTED": fail(409,"INVALID_TIMESHEET_STATE","Seules les feuilles soumises peuvent être validées.")
# #     sheet.status="APPROVED";sheet.approved_at=utcnow();sheet.approved_by=user.id;sheet.manager_note=None
# #     audit(db,user,"TIMESHEET_APPROVED",sheet.employee_code,f"Feuille CDI semaine {sheet.week_start.isoformat()} validée ({sum(float(e.get('hours',0)) for e in sheet.entries)} h)")
# #     db.commit();db.refresh(sheet);return _timesheet_out(sheet,db.get(Employee,sheet.employee_code))
# # @router.post('/admin/timesheets/{sheet_id}/return')
# # def return_timesheet(sheet_id:UUID,data:TimesheetRejectIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     sheet=db.scalar(select(Timesheet).where(Timesheet.id==sheet_id).with_for_update())
# #     if not sheet: fail(404,"NOT_FOUND","Timesheet introuvable.")
# #     if sheet.status!="SUBMITTED": fail(409,"INVALID_TIMESHEET_STATE","Seules les feuilles soumises peuvent être renvoyées.")
# #     sheet.status="RETURNED";sheet.manager_note=data.reason.strip()
# #     audit(db,user,"TIMESHEET_RETURNED",sheet.employee_code,f"Feuille CDI semaine {sheet.week_start.isoformat()} renvoyée : {sheet.manager_note}")
# #     db.commit();db.refresh(sheet);return _timesheet_out(sheet,db.get(Employee,sheet.employee_code))
# # @router.post('/payments',status_code=201)
# # def create_payment(data:PaymentIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from .store import lock_domain
# #     lock_domain(db,"salary",data.employeeCode)
# #     e=db.get(Employee,data.employeeCode)
# #     if not e:fail(404,"NOT_FOUND","Salarié introuvable.")
# #     db.scalar(select(Employee.employee_code).where(Employee.employee_code==data.employeeCode).with_for_update())
# #     b=balance(db,data.employeeCode)
# #     if data.amount>b['due']:fail(422,"AMOUNT_EXCEEDS_DUE","Le montant dépasse le reste à payer.",{"due":b['due']})
# #     p=Payment(employee_code=data.employeeCode,amount=data.amount,note=data.note,created_by=user.id);db.add(p);audit(db,user,"PAYMENT_CREATED",data.employeeCode,f"Paiement {data.amount} Ar");db.commit();db.refresh(p);return payment_out(p,e)
# # def payment_out(p,e):return {"id":str(p.id),"employeeCode":p.employee_code,"employeeName":f"{e.first_name} {e.last_name}" if e else p.employee_code,"amount":p.amount,"note":p.note or "","date":p.created_at.astimezone(TZ).date().isoformat(),"createdAt":iso(p.created_at)}
# # @router.get('/payments')
# # def payments(employeeCode:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     code=employeeCode
# #     stmt=select(Payment).where(Payment.deleted_at.is_(None)).order_by(Payment.created_at.desc())
# #     if code:stmt=stmt.where(Payment.employee_code==code)
# #     return [payment_out(p,db.get(Employee,p.employee_code)) for p in db.scalars(stmt)]
# # @router.delete('/payments/{payment_id}',status_code=204)
# # def soft_delete_payment(payment_id:str,data:dict=Body(...),user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from uuid import UUID
# #     from .models import Payment
# #     try: pid=UUID(payment_id)
# #     except ValueError: fail(404,"NOT_FOUND","Paiement introuvable.")
# #     payment=db.get(Payment,pid)
# #     if not payment or payment.deleted_at is not None: fail(404,"NOT_FOUND","Paiement introuvable.")
# #     reason=str(data.get("reason","")).strip()
# #     if not reason: fail(400,"VALIDATION_ERROR","Le motif de suppression est obligatoire.")
# #     payment.deleted_at=utcnow(); payment.deleted_by=user.id; payment.deletion_reason=reason
# #     audit(db,user,"PAYMENT_SOFT_DELETED",payment.employee_code,f"Paiement {payment.amount} Ar supprimé (soft delete). Motif: {reason}")
# #     db.commit()
# # @router.get('/payments/deleted')
# # def deleted_payments(employeeCode:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     stmt=select(Payment).where(Payment.deleted_at.is_not(None)).order_by(Payment.deleted_at.desc())
# #     if employeeCode: stmt=stmt.where(Payment.employee_code==employeeCode)
# #     result=[]
# #     for payment in db.scalars(stmt):
# #         item=payment_out(payment,db.get(Employee,payment.employee_code)); item.update(deletedAt=iso(payment.deleted_at),deletedBy=str(payment.deleted_by),deletionReason=payment.deletion_reason); result.append(item)
# #     return result
# # @router.get('/me/payments')
# # def my_payments(user:User=Depends(employee),db:Session=Depends(get_db)):
# #     stmt=select(Payment).where(Payment.employee_code==user.employee_code,Payment.deleted_at.is_(None)).order_by(Payment.created_at.desc())
# #     return [payment_out(p,db.get(Employee,p.employee_code)) for p in db.scalars(stmt)]
# # @router.get('/audit-logs')
# # def audit_logs(action:str|None=None,from_:str|None=Query(None,alias='from'),to_:str|None=Query(None,alias='to'),limit:int=Query(200,ge=1,le=1000),user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from .models import AuditLog
# #     stmt=select(AuditLog).order_by(AuditLog.created_at.desc()).limit(limit)
# #     if action:stmt=stmt.where(AuditLog.action==action)
# #     if from_:stmt=stmt.where(AuditLog.created_at>=datetime.fromisoformat(from_.replace('Z','+00:00')))
# #     if to_:stmt=stmt.where(AuditLog.created_at<=datetime.fromisoformat(to_.replace('Z','+00:00')))
# #     return [{"id":str(x.id),"createdAt":iso(x.created_at),"userLabel":x.user_label,"action":x.action,"targetId":x.target_id,"summary":x.summary} for x in db.scalars(stmt)]

# # from datetime import datetime, date, time, timedelta, timezone
# # from zoneinfo import ZoneInfo
# # from math import radians,sin,cos,asin,sqrt
# # from uuid import UUID
# # from fastapi import Body, APIRouter, Depends, Query
# # from fastapi.responses import Response
# # from pydantic import BaseModel, Field, field_validator
# # from sqlalchemy import select, func, and_, or_
# # from sqlalchemy.orm import Session, selectinload
# # from .core import get_db, current_user, admin, employee, fail, employee_payload, iso, audit, hash_password, settings
# # from .models import User, Employee, Workplace, EmployeeWorkplace, Attendance, AttendanceStatus, PunchSource, SalaryRecord, Payment, AppSettings, Role, Timesheet, utcnow
# # router=APIRouter(tags=["application"])
# # TZ=ZoneInfo(settings.timezone_name)

# # def auto_close_attendance_tick(db: Session, now: datetime | None = None) -> bool:
# #     """Clôture les pointages restés ouverts à 17 h, heure locale, du lundi au vendredi.

# #     La clôture utilise l'heure planifiée (pas l'heure tardive de reprise du serveur),
# #     ce qui évite de rémunérer par erreur la soirée ou le week-end après un oubli.
# #     """
# #     from .store import lock_domain, remove, emit_after_commit

# #     current = (now or utcnow()).astimezone(timezone.utc)
# #     lock_domain(db, "attendance-auto-close", "weekday-17")
# #     opened = db.scalars(
# #         select(Attendance).where(Attendance.status == AttendanceStatus.EN_COURS).with_for_update()
# #     ).all()
# #     changed = False
# #     for attendance in opened:
# #         local_entry = attendance.entry_time.astimezone(TZ)
# #         # Une session n'est jamais clôturée avant son propre jour ouvré à 17 h.
# #         cutoff_local = datetime.combine(local_entry.date(), time(17, 0), tzinfo=TZ)
# #         if local_entry.weekday() >= 5 or local_entry >= cutoff_local:
# #             continue
# #         cutoff_utc = cutoff_local.astimezone(timezone.utc)
# #         if current < cutoff_utc:
# #             continue
# #         minutes = worked_minutes_between(attendance.entry_time, cutoff_utc)
# #         workday = local_entry.date()
# #         amount = calculate_daily_salary(db, attendance.employee_code, workday, minutes)
# #         attendance.exit_time = cutoff_utc
# #         attendance.status = AttendanceStatus.TERMINEE
# #         attendance.worked_minutes = minutes
# #         attendance.daily_salary = amount
# #         # Le modèle ne possède pas encore de source AUTO dédiée; EMPLOYEE conserve
# #         # la compatibilité de l'énumération actuelle. La session est clôturée serveur.
# #         attendance.exit_source = PunchSource.EMPLOYEE
# #         cumulative = int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount), 0)).where(
# #             SalaryRecord.employee_code == attendance.employee_code
# #         )) or 0)
# #         db.add(SalaryRecord(
# #             attendance_id=attendance.id,
# #             employee_code=attendance.employee_code,
# #             date=workday,
# #             minutes=minutes,
# #             amount=amount,
# #             cumulative_salary=cumulative + amount,
# #         ))
# #         remove(db, "attendance_tracking", str(attendance.id))
# #         changed = True
# #     if changed:
# #         emit_after_commit(db, {"type": "attendance.updated"})
# #     return changed
# # class EmployeeCreate(BaseModel):
# #     employeeCode:str; firstName:str; lastName:str; email:str|None=None; phone:str|None=None; position:str|None=""; hireDate:date|None=None; address:str|None=None; baseDailySalary:int=Field(default=0,ge=0); contractType:str="JOURNALIER"; monthlySalary:int|None=Field(default=None,gt=0); departmentIds:list[str]=Field(min_length=1); password:str=Field(min_length=6)
# #     @field_validator("contractType")
# #     @classmethod
# #     def valid_contract(cls,v):
# #         if v not in {"JOURNALIER","CDI"}: raise ValueError("contractType doit être JOURNALIER ou CDI")
# #         return v
# # class EmployeePatch(BaseModel): firstName:str|None=None; lastName:str|None=None; email:str|None=None; phone:str|None=None; position:str|None=None; hireDate:date|None=None; address:str|None=None; baseDailySalary:int|None=Field(default=None,ge=0); contractType:str|None=None; monthlySalary:int|None=Field(default=None,gt=0); departmentIds:list[str]|None=None
# # class ActiveIn(BaseModel): active:bool
# # class PasswordUpdate(BaseModel): newPassword:str=Field(min_length=6)
# # class WorkplaceIn(BaseModel): name:str; latitude:float=Field(ge=-90,le=90); longitude:float=Field(ge=-180,le=180); radiusMeters:int=Field(default=100,ge=1,le=100000); geofencingEnabled:bool=True
# # class WorkplacePatch(BaseModel): name:str|None=None; latitude:float|None=Field(default=None,ge=-90,le=90); longitude:float|None=Field(default=None,ge=-180,le=180); radiusMeters:int|None=Field(default=None,ge=1,le=100000); geofencingEnabled:bool|None=None
# # class Location(BaseModel): latitude:float=Field(ge=-90,le=90); longitude:float=Field(ge=-180,le=180); altitude:float|None=None; accuracy:float=Field(default=0,ge=0); address:str|None=None
# # class ClockIn(BaseModel): workplaceId:UUID; location:Location
# # class ClockOut(BaseModel): location:Location
# # class AdminClockIn(BaseModel): employeeCode:str=Field(min_length=1,max_length=30); workplaceId:UUID
# # class AdminClockOut(BaseModel): exitTime:datetime|None=None
# # class PaymentIn(BaseModel): employeeCode:str; amount:int=Field(gt=0); note:str|None=None
# # class SettingsIn(BaseModel): dailySalary:int|None=Field(default=None,ge=0); normalWorkMinutes:int|None=Field(default=None,gt=0,le=1440); toleranceMinutes:int|None=Field(default=None,ge=0); normalEntryTime:str|None=None; presenceCheckEnabled:bool|None=None; presenceCheckIntervalMinutes:int|None=Field(default=None,ge=15,le=720); companyName:str|None=None; companyAddress:str|None=None; companyPhone:str|None=None; companyEmail:str|None=None; companyNif:str|None=None; companyStat:str|None=None; defaultTaxRate:float|None=Field(default=None,ge=0,le=100); documentFooter:str|None=None

# # def workplace_out(w): return {"id":str(w.id),"name":w.name,"latitude":float(w.latitude),"longitude":float(w.longitude),"radiusMeters":w.radius_meters,"geofencingEnabled":w.geofencing_enabled}
# # def haversine(lat1,lon1,lat2,lon2):
# #     r=6371000; a=radians(lat2-lat1); b=radians(lon2-lon1); h=sin(a/2)**2+cos(radians(lat1))*cos(radians(lat2))*sin(b/2)**2
# #     return 2*r*asin(sqrt(h))
# # def day_bounds(now=None):
# #     here=(now or utcnow()).astimezone(TZ); start=datetime.combine(here.date(),time.min,TZ).astimezone(timezone.utc); return here.date(),start,start+timedelta(days=1)
# # def worked_minutes_between(start: datetime, end: datetime) -> int:
# #     """Minutes écoulées moins le chevauchement avec la pause fixe 12:00–13:00 locale."""
# #     if start.tzinfo is None:
# #         start = start.replace(tzinfo=timezone.utc)
# #     if end.tzinfo is None:
# #         end = end.replace(tzinfo=timezone.utc)
# #     start_utc, end_utc = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
# #     elapsed = max(0, (end_utc - start_utc).total_seconds())
# #     cursor = start_utc.astimezone(TZ).date()
# #     last_day = end_utc.astimezone(TZ).date()
# #     lunch_seconds = 0
# #     while cursor <= last_day:
# #         if cursor.weekday() < 5:
# #             lunch_start = datetime.combine(cursor, time(12, 0), tzinfo=TZ).astimezone(timezone.utc)
# #             lunch_end = datetime.combine(cursor, time(13, 0), tzinfo=TZ).astimezone(timezone.utc)
# #             lunch_seconds += max(0, (min(end_utc, lunch_end) - max(start_utc, lunch_start)).total_seconds())
# #         cursor += timedelta(days=1)
# #     return max(0, round((elapsed - lunch_seconds) / 60))

# # def clamp_employee_exit_to_schedule(start: datetime, end: datetime) -> datetime:
# #     """Pour une sortie tardive, ne jamais compter après 17 h le jour ouvré de l'entrée."""
# #     local_start = start.astimezone(TZ)
# #     local_end = end.astimezone(TZ)
# #     cutoff = datetime.combine(local_start.date(), time(17, 0), tzinfo=TZ)
# #     if local_start.weekday() < 5 and local_start < cutoff and local_end >= cutoff:
# #         return cutoff.astimezone(timezone.utc)
# #     return end
# # def gps(w,loc):
# #     distance=round(haversine(float(w.latitude),float(w.longitude),loc.latitude,loc.longitude),1); within=distance<=w.radius_meters
# #     return {"employeeLatitude":loc.latitude,"employeeLongitude":loc.longitude,"departmentLatitude":float(w.latitude),"departmentLongitude":float(w.longitude),"withinRadius":within,"distance":distance,"radiusMeters":w.radius_meters}
# # def att_out(a,db,with_names=False):
# #     emp=db.get(Employee,a.employee_code); w=db.get(Workplace,a.workplace_id) if a.workplace_id else None
# #     from .store import rows
# #     site=next((x for x in rows(db,"sites") if x.get("id")==str(a.site_id)),None) if a.site_id else None
# #     result={"id":str(a.id),"employeeCode":a.employee_code,"workDate":a.entry_time.astimezone(TZ).date().isoformat(),"workplaceId":str(a.workplace_id) if a.workplace_id else None,"departmentName":a.department_name,"siteId":str(a.site_id) if a.site_id else None,"status":a.status.value,"entryTime":iso(a.entry_time),"exitTime":iso(a.exit_time),"workedMinutes":a.worked_minutes,"dailySalary":a.daily_salary,"entrySource":a.entry_source.value,"exitSource":a.exit_source.value if a.exit_source else None,"entryLocation":a.entry_location,"exitLocation":a.exit_location,"entryGpsCheck":a.entry_gps_check,"exitGpsCheck":a.exit_gps_check}
# #     if with_names: result.update(employeeName=f"{emp.first_name} {emp.last_name}" if emp else "",siteName=site.get("name") if site else None)
# #     return result
# # def balance(db,code):
# #     earned=db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==code)) or 0
# #     paid=db.scalar(select(func.coalesce(func.sum(Payment.amount),0)).where(Payment.employee_code==code,Payment.deleted_at.is_(None))) or 0
# #     return {"earned":int(earned),"paid":int(paid),"due":int(earned-paid)}
# # def ensure_employee_access(user,code):
# #     if user.role==Role.employee and user.employee_code!=code: fail(403,"FORBIDDEN","Accès réservé à vos données.")

# # def parse_uuid(value,label="identifiant"):
# #     try:return UUID(str(value))
# #     except (ValueError,TypeError,AttributeError):fail(400,"VALIDATION_ERROR",f"Le {label} est invalide.")

# # def check_workplace(db,code,wid):
# #     try: parsed=UUID(str(wid))
# #     except (ValueError,TypeError,AttributeError): fail(400,"VALIDATION_ERROR","Identifiant du lieu invalide.")
# #     w=db.get(Workplace,parsed)
# #     if not w: fail(404,"NOT_FOUND","Lieu de travail introuvable.")
# #     if not db.get(Employee,code) or not any(str(x.id)==str(w.id) for x in db.get(Employee,code).workplaces): fail(422,"DEPARTMENT_NOT_ALLOWED","Vous n'êtes pas autorisé à pointer sur ce lieu.")
# #     return w

# # def calculate_daily_salary(db,code,work_date,minutes):
# #     e=db.get(Employee,code); st=work_date
# #     prev=db.scalars(select(SalaryRecord.minutes).where(SalaryRecord.employee_code==code,SalaryRecord.date==st)).all(); all_minutes=sum(prev)+minutes
# #     cfg=db.get(AppSettings,1); normal=cfg.normal_work_minutes if cfg else 480
# #     from math import floor
# #     total=floor(e.base_daily_salary*min(all_minutes,normal)/normal+0.5) if normal else 0
# #     previously=sum(db.scalars(select(SalaryRecord.amount).where(SalaryRecord.employee_code==code,SalaryRecord.date==st)).all())
# #     return max(0,total-previously)

# # @router.get('/employees')
# # def employees(active:bool|None=None,q:str|None=None,departmentId:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     stmt=select(Employee).options(selectinload(Employee.workplaces)).order_by(Employee.last_name,Employee.first_name)
# #     if active is not None: stmt=stmt.where(Employee.active==active)
# #     if q: stmt=stmt.where((Employee.first_name.ilike(f"%{q}%"))|(Employee.last_name.ilike(f"%{q}%"))|(Employee.employee_code.ilike(f"%{q}%")))
# #     if departmentId: stmt=stmt.join(Employee.workplaces).where(Workplace.id==parse_uuid(departmentId,"lieu de travail"))
# #     return [employee_payload(e,db) for e in db.scalars(stmt).unique()]
# # @router.get('/employees/{code}')
# # def get_employee(code:str,user:User=Depends(current_user),db:Session=Depends(get_db)):
# #     ensure_employee_access(user,code); e=db.scalar(select(Employee).options(selectinload(Employee.workplaces)).where(Employee.employee_code==code))
# #     if not e: fail(404,"NOT_FOUND","Salarié introuvable.")
# #     return employee_payload(e,db)
# # @router.get('/me/employee')
# # def my_employee(user:User=Depends(employee),db:Session=Depends(get_db)): return get_employee(user.employee_code,user,db)
# # @router.post('/employees',status_code=201)
# # def create_employee(data:EmployeeCreate,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     code=data.employeeCode.strip()
# #     if not code or len(code)>30: fail(400,"VALIDATION_ERROR","L'identifiant salarié est obligatoire et limité à 30 caractères.")
# #     if not data.firstName.strip() or not data.lastName.strip(): fail(400,"VALIDATION_ERROR","Le prénom et le nom sont obligatoires.")
# #     if db.scalar(select(Employee.employee_code).where(func.lower(Employee.employee_code)==code.lower())): fail(409,"EMPLOYEE_CODE_TAKEN","Cet identifiant est déjà utilisé par un autre salarié.")
# #     ws=[]
# #     for wid in data.departmentIds:
# #         w=db.get(Workplace,parse_uuid(wid,"lieu de travail"))
# #         if not w: fail(400,"VALIDATION_ERROR","Un lieu de travail est invalide.")
# #         ws.append(w)
# #     email=data.email.strip().lower() if data.email and data.email.strip() else None
# #     if email and db.scalar(select(User.id).where(func.lower(User.email)==email)): fail(409,"EMAIL_TAKEN","Cette adresse e-mail est déjà utilisée.")
# #     if data.contractType=="CDI" and not data.monthlySalary: fail(400,"VALIDATION_ERROR","Le salaire mensuel est obligatoire pour un contrat CDI.")
# #     e=Employee(employee_code=code,first_name=data.firstName.strip(),last_name=data.lastName.strip(),email=email,phone=data.phone,position=data.position or "",hire_date=data.hireDate,address=data.address,base_daily_salary=data.baseDailySalary,contract_type=data.contractType,monthly_salary=data.monthlySalary,workplaces=ws)
# #     db.add(e); db.flush(); db.add(User(role=Role.employee,employee_code=code,email=email,password_hash=hash_password(data.password))); audit(db,user,"EMPLOYEE_CREATED",code,f"Salarié {e.first_name} {e.last_name} ({code}) créé"); db.commit(); return employee_payload(e,db)
# # @router.patch('/employees/{code}')
# # def patch_employee(code:str,data:EmployeePatch,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from .store import lock_domain
# #     lock_domain(db,"employees",code)
# #     e=db.get(Employee,code)
# #     if not e: fail(404,"NOT_FOUND","Salarié introuvable.")
# #     account=db.scalar(select(User).where(User.employee_code==code))
# #     fields=data.model_fields_set
# #     for field,key in [("firstName","first_name"),("lastName","last_name"),("email","email"),("phone","phone"),("position","position"),("hireDate","hire_date"),("address","address"),("baseDailySalary","base_daily_salary"),("contractType","contract_type"),("monthlySalary","monthly_salary")]:
# #         if field in fields:
# #             v=getattr(data,field)
# #             if field in ("firstName","lastName") and (v is None or not v.strip()): fail(400,"VALIDATION_ERROR","Le prénom et le nom ne peuvent pas être vides.")
# #             if field=="baseDailySalary" and v is None: fail(400,"VALIDATION_ERROR","Le salaire journalier ne peut pas être nul.")
# #             if field=="email":
# #                 email=v.strip().lower() if v and v.strip() else None
# #                 if email and db.scalar(select(User.id).where(func.lower(User.email)==email,User.id!=account.id if account else True)): fail(409,"EMAIL_TAKEN","Cette adresse e-mail est déjà utilisée.")
# #                 e.email=email
# #                 if account: account.email=email
# #             else: setattr(e,key,v.strip() if field in ("firstName","lastName") else (v or "" if field=="position" else v))
# #     if "contractType" in fields and data.contractType not in {"JOURNALIER","CDI"}: fail(400,"VALIDATION_ERROR","Le type de contrat doit être JOURNALIER ou CDI.")
# #     if e.contract_type=="CDI" and not e.monthly_salary: fail(400,"VALIDATION_ERROR","Le salaire mensuel est obligatoire pour un contrat CDI.")
# #     if "departmentIds" in fields:
# #         if data.departmentIds is None: fail(400,"VALIDATION_ERROR","Au moins un lieu de travail est requis.")
# #         if not data.departmentIds: fail(400,"VALIDATION_ERROR","Au moins un lieu de travail est requis.")
# #         selected=[db.get(Workplace,parse_uuid(i,"lieu de travail")) for i in data.departmentIds]
# #         if any(w is None for w in selected): fail(400,"VALIDATION_ERROR","Un lieu de travail est invalide.")
# #         e.workplaces=selected
# #     audit(db,user,"EMPLOYEE_UPDATED",code,"Fiche salarié modifiée");db.commit();return employee_payload(e,db)
# # @router.patch('/employees/{code}/active',status_code=204)
# # def active_employee(code:str,data:ActiveIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from .store import lock_domain
# #     lock_domain(db,"employees",code)
# #     e=db.get(Employee,code); u=db.scalar(select(User).where(User.employee_code==code))
# #     if not e or not u:fail(404,"NOT_FOUND","Salarié introuvable.")
# #     e.active=data.active;u.active=data.active;u.token_version+=1
# #     if not data.active: db.execute(__import__('sqlalchemy').update(__import__('app.models',fromlist=['RefreshToken']).RefreshToken).where(__import__('app.models',fromlist=['RefreshToken']).RefreshToken.user_id==u.id).values(revoked_at=utcnow()))
# #     audit(db,user,"EMPLOYEE_ENABLED" if data.active else "EMPLOYEE_DISABLED",code,"Statut du salarié modifié");uid=str(u.id);db.commit()
# #     if not data.active:
# #         from .store import emit_after_commit
# #         emit_after_commit(db,{"type":"session.revoked"},{uid})
# # @router.put('/employees/{code}/password',status_code=204)
# # def employee_password(code:str,data:PasswordUpdate,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from .store import lock_domain
# #     lock_domain(db,"employees",code)
# #     u=db.scalar(select(User).where(User.employee_code==code))
# #     if not u:fail(404,"NOT_FOUND","Salarié introuvable.")
# #     u.password_hash=hash_password(data.newPassword);u.token_version+=1
# #     from .models import RefreshToken
# #     db.execute(__import__('sqlalchemy').update(RefreshToken).where(RefreshToken.user_id==u.id).values(revoked_at=utcnow()))
# #     audit(db,user,"EMPLOYEE_PASSWORD_CHANGED",code,"Mot de passe de salarié modifié");uid=str(u.id);db.commit()
# #     from .store import emit_after_commit
# #     emit_after_commit(db,{"type":"session.revoked"},{uid})
# # @router.delete('/employees/{code}',status_code=204)
# # def delete_employee(code:str,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from .store import lock_domain
# #     lock_domain(db,"employees",code)
# #     e=db.get(Employee,code)
# #     if not e:fail(404,"NOT_FOUND","Salarié introuvable.")
# #     if db.scalar(select(Attendance.id).where(Attendance.employee_code==code).limit(1)) or db.scalar(select(Payment.id).where(Payment.employee_code==code).limit(1)):fail(409,"HAS_HISTORY","Ce salarié possède un historique. Désactivez-le plutôt.")
# #     u=db.scalar(select(User).where(User.employee_code==code))
# #     if u:
# #         from .store import rows,save,remove
# #         uid=str(u.id)
# #         for chat in rows(db,"chats"):
# #             if chat.get("directUserId")==uid:
# #                 chat_id=str(chat.get("id"))
# #                 for m in rows(db,"messages"):
# #                     if m.get("chatId")==chat_id: remove(db,"messages",str(m.get("id")))
# #                 for r in rows(db,"reads"):
# #                     if r.get("chatId")==chat_id: remove(db,"reads",f"{chat_id}:{r.get('userId')}")
# #                 remove(db,"chats",chat_id)
# #             elif uid in chat.get("memberIds",[]):
# #                 chat["memberIds"]=[x for x in chat.get("memberIds",[]) if x!=uid];save(db,"chats",chat,str(chat["id"]))
# #         for domain in ("site_members","leaves","attendance_tracking"):
# #             for item in rows(db,domain):
# #                 if item.get("employeeCode")==code or (domain=="attendance_tracking" and item.get("employeeCode")==code):remove(db,domain,str(item.get("id") or item.get("attendanceId")))
# #     else: uid=None
# #     audit(db,user,"EMPLOYEE_DELETED",code,f"Salarié {e.first_name} {e.last_name} ({code}) supprimé");db.delete(e);db.commit()
# #     if uid:
# #         from .store import emit_after_commit
# #         emit_after_commit(db,{"type":"session.revoked"},{uid})
# # @router.get('/employees/{code}/balance')
# # def employee_balance(code:str,user:User=Depends(current_user),db:Session=Depends(get_db)):ensure_employee_access(user,code);return balance(db,code)
# # @router.get('/me/balance')
# # def my_balance(user:User=Depends(employee),db:Session=Depends(get_db)):return balance(db,user.employee_code)

# # @router.get('/workplaces')
# # def workplaces(user:User=Depends(current_user),db:Session=Depends(get_db)):
# #     stmt=select(Workplace).order_by(Workplace.name)
# #     if user.role==Role.employee:
# #         employee_row=db.get(Employee,user.employee_code)
# #         if not employee_row:return []
# #         return [workplace_out(w) for w in employee_row.workplaces]
# #     return [workplace_out(w) for w in db.scalars(stmt)]
# # @router.post('/workplaces',status_code=201)
# # def create_workplace(data:WorkplaceIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     w=Workplace(name=data.name,latitude=data.latitude,longitude=data.longitude,radius_meters=data.radiusMeters,geofencing_enabled=data.geofencingEnabled);db.add(w);db.flush();audit(db,user,"WORKPLACE_CREATED",w.id,w.name);db.commit();return workplace_out(w)
# # @router.patch('/workplaces/{wid}')
# # def update_workplace(wid:str,data:WorkplacePatch,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from .store import lock_domain
# #     lock_domain(db,"workplaces",wid)
# #     w=db.get(Workplace,parse_uuid(wid,"lieu de travail"));
# #     if not w:fail(404,"NOT_FOUND","Lieu de travail introuvable.")
# #     for src,dst in [("name","name"),("latitude","latitude"),("longitude","longitude"),("radiusMeters","radius_meters"),("geofencingEnabled","geofencing_enabled")]:
# #         if src in data.model_fields_set:
# #             value=getattr(data,src)
# #             if value is None: fail(400,"VALIDATION_ERROR",f"Le champ {src} ne peut pas être nul.")
# #             if src=="name" and not value.strip(): fail(400,"VALIDATION_ERROR","Le nom du lieu est obligatoire.")
# #             setattr(w,dst,value.strip() if src=="name" else value)
# #     audit(db,user,"WORKPLACE_UPDATED",w.id,w.name);db.commit();return workplace_out(w)
# # @router.delete('/workplaces/{wid}',status_code=204)
# # def delete_workplace(wid:str,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from .store import lock_domain,rows,save
# #     lock_domain(db,"workplaces",wid)
# #     w=db.get(Workplace,parse_uuid(wid,"lieu de travail"));
# #     if not w:fail(404,"NOT_FOUND","Lieu de travail introuvable.")
# #     for site in rows(db,"sites"):
# #         if site.get("workplaceId")==str(w.id): site["workplaceId"]=None;save(db,"sites",site,str(site["id"]))
# #     audit(db,user,"WORKPLACE_DELETED",w.id,w.name);db.delete(w);db.commit()
# # @router.get('/settings')
# # def get_settings(user:User=Depends(current_user),db:Session=Depends(get_db)):
# #     s=db.get(AppSettings,1)
# #     if not s:return {"dailySalary":20000,"normalWorkMinutes":480,"toleranceMinutes":10,"normalEntryTime":"08:00","presenceCheckEnabled":True,"presenceCheckIntervalMinutes":60,"companyName":"","companyAddress":"","companyPhone":"","companyEmail":"","companyNif":"","companyStat":"","defaultTaxRate":0,"documentFooter":""}
# #     return settings_out(s)
# # def settings_out(s):return {"dailySalary":s.daily_salary,"normalWorkMinutes":s.normal_work_minutes,"toleranceMinutes":s.tolerance_minutes,"normalEntryTime":s.normal_entry_time,"presenceCheckEnabled":s.presence_check_enabled,"presenceCheckIntervalMinutes":s.presence_check_interval_minutes,"companyName":s.company_name or "","companyAddress":s.company_address or "","companyPhone":s.company_phone or "","companyEmail":s.company_email or "","companyNif":s.company_nif or "","companyStat":s.company_stat or "","defaultTaxRate":float(s.default_tax_rate or 0),"documentFooter":s.document_footer or ""}
# # @router.put('/settings')
# # def put_settings(data:SettingsIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     s=db.get(AppSettings,1) or AppSettings(id=1);db.add(s)
# #     for a,b in [("dailySalary","daily_salary"),("normalWorkMinutes","normal_work_minutes"),("toleranceMinutes","tolerance_minutes"),("normalEntryTime","normal_entry_time"),("presenceCheckEnabled","presence_check_enabled"),("presenceCheckIntervalMinutes","presence_check_interval_minutes"),("companyName","company_name"),("companyAddress","company_address"),("companyPhone","company_phone"),("companyEmail","company_email"),("companyNif","company_nif"),("companyStat","company_stat"),("defaultTaxRate","default_tax_rate"),("documentFooter","document_footer")]:
# #         if a in data.model_fields_set:
# #             value=getattr(data,a)
# #             if value is None and not (a.startswith("company") or a=="documentFooter"):
# #                 fail(400,"VALIDATION_ERROR",f"Le champ {a} ne peut pas être nul.")
# #             if a=="normalEntryTime" and value is not None:
# #                 try: datetime.strptime(value,"%H:%M")
# #                 except ValueError: fail(400,"VALIDATION_ERROR","Heure d'entrée invalide (HH:mm).")
# #             if a.startswith("company") or a=="documentFooter": value=value or ""
# #             setattr(s,b,value)
# #     audit(db,user,"SETTINGS_UPDATED",1,"Paramètres modifiés");db.commit();return settings_out(s)

# # @router.post('/attendance/clock-in')
# # def clock_in(data:ClockIn,user:User=Depends(employee),db:Session=Depends(get_db)):
# #     code=user.employee_code
# #     emp=db.get(Employee,code)
# #     if emp and emp.contract_type=="CDI": fail(403,"CONTRACT_USES_TIMESHEET","Le contrat CDI utilise le Timesheet hebdomadaire, pas le pointage direct.")
# #     from .store import lock_domain
# #     lock_domain(db,"attendance",code)
# #     if db.scalar(select(Attendance.id).where(Attendance.employee_code==code,Attendance.status==AttendanceStatus.EN_COURS)):fail(409,"ALREADY_CLOCKED_IN","Vous avez déjà un pointage en cours.")
# #     w=check_workplace(db,code,data.workplaceId);check=gps(w,data.location)
# #     if w.geofencing_enabled and not check['withinRadius']:fail(422,"GPS_OUT_OF_RANGE","Pointage refusé — vous êtes en dehors du rayon autorisé.",{"distance":check['distance'],"radiusMeters":w.radius_meters})
# #     at=Attendance(employee_code=code,workplace_id=w.id,department_name=w.name,status=AttendanceStatus.EN_COURS,entry_time=utcnow(),entry_source=PunchSource.EMPLOYEE,entry_location=data.location.model_dump(),entry_gps_check=check)
# #     from .sites_api import _effective_site_id
# #     site_id=_effective_site_id(db,w.id,at.entry_time,None)
# #     if site_id:
# #         try: at.site_id=UUID(site_id)
# #         except (ValueError,TypeError): pass
# #     db.add(at);db.commit();db.refresh(at)
# #     from .store import emit_after_commit
# #     emit_after_commit(db,{"type":"attendance.updated"})
# #     return {"attendance":att_out(at,db),"gpsCheck":check}
# # @router.post('/attendance/clock-out')
# # def clock_out(data:ClockOut,user:User=Depends(employee),db:Session=Depends(get_db)):
# #     from .store import lock_domain
# #     lock_domain(db,"attendance",user.employee_code)
# #     at=db.scalar(select(Attendance).where(Attendance.employee_code==user.employee_code,Attendance.status==AttendanceStatus.EN_COURS).with_for_update())
# #     if not at:fail(409,"NO_OPEN_SESSION","Aucun pointage en cours.")
# #     w=db.get(Workplace,at.workplace_id) if at.workplace_id else None; check=gps(w,data.location) if w else {"withinRadius":True,"distance":0,"radiusMeters":0,"location":data.location.model_dump()}
# #     now=clamp_employee_exit_to_schedule(at.entry_time,utcnow());mins=worked_minutes_between(at.entry_time,now);workday=at.entry_time.astimezone(TZ).date();amount=calculate_daily_salary(db,user.employee_code,workday,mins)
# #     at.exit_time=now;at.status=AttendanceStatus.TERMINEE;at.worked_minutes=mins;at.daily_salary=amount;at.exit_source=PunchSource.EMPLOYEE;at.exit_location=data.location.model_dump();at.exit_gps_check=check
# #     prev=int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==user.employee_code)) or 0);db.add(SalaryRecord(attendance_id=at.id,employee_code=user.employee_code,date=workday,minutes=mins,amount=amount,cumulative_salary=prev+amount))
# #     from .store import emit_after_commit, remove
# #     remove(db,"attendance_tracking",str(at.id))
# #     db.commit()
# #     emit_after_commit(db,{"type":"attendance.updated"})
# #     return {"workedMinutes":mins,"dailySalary":amount,"gpsCheck":check}
# # @router.get('/me/attendance/today')
# # def today_att(user:User=Depends(employee),db:Session=Depends(get_db)):
# #     d,start,end=day_bounds()
# #     rows=db.scalars(select(Attendance).where(
# #         Attendance.employee_code==user.employee_code,
# #         or_(and_(Attendance.entry_time>=start,Attendance.entry_time<end), Attendance.status==AttendanceStatus.EN_COURS)
# #     ).order_by(Attendance.entry_time)).all()
# #     return [att_out(a,db) for a in rows]
# # @router.get('/me/attendance')
# # def my_att(limit:int=Query(60,ge=1,le=300),user:User=Depends(employee),db:Session=Depends(get_db)):
# #     rows=db.scalars(select(Attendance).where(Attendance.employee_code==user.employee_code).order_by(Attendance.entry_time.desc()).limit(limit)).all();return [att_out(a,db) for a in rows]
# # @router.get('/attendance')
# # def list_att(date_:str|None=Query(None,alias='date'),from_:str|None=Query(None,alias='from'),to_:str|None=Query(None,alias='to'),employeeCode:str|None=None,siteId:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     stmt=select(Attendance).order_by(Attendance.entry_time.desc())
# #     def valid_day(v,label):
# #         try:return date.fromisoformat(v)
# #         except (ValueError,TypeError):fail(400,"VALIDATION_ERROR",f"La date {label} est invalide.")
# #     if date_:
# #         target=valid_day(date_,"date"); ds=datetime.combine(target,time.min,TZ).astimezone(timezone.utc); de=ds+timedelta(days=1);stmt=stmt.where(Attendance.entry_time>=ds,Attendance.entry_time<de)
# #     if from_:
# #         target=valid_day(from_,"from"); ds=datetime.combine(target,time.min,TZ).astimezone(timezone.utc);stmt=stmt.where(Attendance.entry_time>=ds)
# #     if to_:
# #         target=valid_day(to_,"to"); de=datetime.combine(target+timedelta(days=1),time.min,TZ).astimezone(timezone.utc);stmt=stmt.where(Attendance.entry_time<de)
# #     if employeeCode:stmt=stmt.where(Attendance.employee_code==employeeCode)
# #     if siteId:
# #         try: site_uuid=UUID(siteId)
# #         except (ValueError,TypeError):fail(400,"VALIDATION_ERROR","Identifiant chantier invalide.")
# #         stmt=stmt.where(Attendance.site_id==site_uuid)
# #     return [att_out(a,db,True) for a in db.scalars(stmt.order_by(None).order_by(Attendance.entry_time.asc()))]
# # @router.post('/admin/attendance/clock-in')
# # def admin_clock_in(data:AdminClockIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     code=data.employeeCode.strip(); emp=db.get(Employee,code)
# #     if not emp:fail(404,"NOT_FOUND","Salarié introuvable.")
# #     if emp.contract_type=="CDI": fail(403,"CONTRACT_USES_TIMESHEET","Le contrat CDI utilise le Timesheet hebdomadaire, pas le pointage direct.")
# #     if not emp.active:fail(422,"ACCOUNT_DISABLED","Ce salarié est désactivé.")
# #     from .store import lock_domain
# #     lock_domain(db,"attendance",code)
# #     w=db.get(Workplace,data.workplaceId)
# #     if not w:fail(404,"NOT_FOUND","Lieu de travail introuvable.")
# #     if db.scalar(select(Attendance.id).where(Attendance.employee_code==code,Attendance.status==AttendanceStatus.EN_COURS)):fail(409,"ALREADY_CLOCKED_IN","Ce salarié a déjà un pointage en cours.")
# #     a=Attendance(employee_code=code,workplace_id=w.id,department_name=w.name,entry_time=utcnow(),entry_source=PunchSource.ADMIN)
# #     from .store import emit_after_commit
# #     from .sites_api import _effective_site_id
# #     site_id=_effective_site_id(db,w.id,a.entry_time,None)
# #     if site_id:
# #         try:a.site_id=UUID(site_id)
# #         except (ValueError,TypeError):pass
# #     db.add(a);db.flush();audit(db,user,"ATTENDANCE_CREATED",a.id,f"Pointage démarré à distance pour {emp.first_name} {emp.last_name} ({w.name})");attendance_id=str(a.id);db.commit();emit_after_commit(db,{"type":"attendance.updated"});return {"id":attendance_id}
# # @router.post('/admin/attendance/{aid}/clock-out')
# # def admin_clock_out(aid:UUID,data:AdminClockOut,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     a=db.get(Attendance,aid);
# #     if not a:fail(404,"NOT_FOUND","Pointage introuvable.")
# #     from .store import lock_domain
# #     lock_domain(db,"attendance",a.employee_code)
# #     a=db.scalar(select(Attendance).where(Attendance.id==aid).with_for_update())
# #     if a.status!=AttendanceStatus.EN_COURS:fail(409,"ALREADY_FINISHED","Ce pointage est déjà terminé.")
# #     exit_time=data.exitTime or utcnow()
# #     if exit_time.tzinfo is None: exit_time=exit_time.replace(tzinfo=TZ)
# #     if exit_time<a.entry_time or exit_time>utcnow():fail(400,"VALIDATION_ERROR","Heure de sortie invalide.")
# #     mins=worked_minutes_between(a.entry_time,exit_time);d=a.entry_time.astimezone(TZ).date();amount=calculate_daily_salary(db,a.employee_code,d,mins);a.exit_time=exit_time;a.status=AttendanceStatus.TERMINEE;a.worked_minutes=mins;a.daily_salary=amount;a.exit_source=PunchSource.ADMIN
# #     prev=int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==a.employee_code)) or 0);db.add(SalaryRecord(attendance_id=a.id,employee_code=a.employee_code,date=d,minutes=mins,amount=amount,cumulative_salary=prev+amount));audit(db,user,"ATTENDANCE_UPDATED",a.id,"Pointage arrêté à distance")
# #     from .store import emit_after_commit, remove
# #     remove(db,"attendance_tracking",str(a.id))
# #     db.commit()
# #     emit_after_commit(db,{"type":"attendance.updated"})
# #     return {"workedMinutes":mins,"dailySalary":amount}
# # @router.get('/me/salary')
# # def my_salary(user:User=Depends(employee),db:Session=Depends(get_db)):
# #     rows=db.scalars(select(SalaryRecord).where(SalaryRecord.employee_code==user.employee_code).order_by(SalaryRecord.created_at.desc())).all();bal=balance(db,user.employee_code);return {"records":[{"id":str(r.id),"employeeCode":r.employee_code,"attendanceId":str(r.attendance_id),"workDate":r.date.isoformat(),"workedMinutes":r.minutes,"dailySalary":r.amount,"cumulativeSalary":r.cumulative_salary,"createdAt":iso(r.created_at)} for r in rows],**bal,"totalMinutes":sum(r.minutes for r in rows)}
# # @router.get('/salary/summary')
# # def salary_summary(user:User=Depends(admin),db:Session=Depends(get_db)):
# #     result=[]; totals={"earned":0,"paid":0,"due":0}
# #     for e in db.scalars(select(Employee).order_by(Employee.last_name,Employee.first_name)):
# #         b=balance(db,e.employee_code);result.append({"employee":employee_payload(e,db),**b});
# #         for k in totals:totals[k]+=b[k]
# #     return {"rows":result,"totals":totals}
# # class TimesheetEntryIn(BaseModel):
# #     hours:float=Field(ge=0,le=24)
# #     note:str|None=Field(default=None,max_length=500)
# # class TimesheetSaveIn(BaseModel): entries:list[TimesheetEntryIn]=Field(min_length=7,max_length=7)
# # class TimesheetRejectIn(BaseModel): reason:str=Field(min_length=3,max_length=1000)
# # def _timesheet_out(sheet, employee_row=None):
# #     return {"id":str(sheet.id),"employeeCode":sheet.employee_code,"employeeName":f"{employee_row.first_name} {employee_row.last_name}" if employee_row else None,"weekStart":sheet.week_start.isoformat(),"entries":sheet.entries,"status":sheet.status,"submittedAt":iso(sheet.submitted_at),"approvedAt":iso(sheet.approved_at),"approvedBy":str(sheet.approved_by) if sheet.approved_by else None,"managerNote":sheet.manager_note,"totalHours":sum(float(e.get("hours",0)) for e in sheet.entries)}
# # def _require_cdi(db, code):
# #     emp=db.get(Employee,code)
# #     if not emp: fail(404,"NOT_FOUND","Salarié introuvable.")
# #     if emp.contract_type!="CDI": fail(403,"CONTRACT_USES_CLOCKING","Les salariés journaliers utilisent le pointage direct, pas les Timesheets.")
# #     return emp
# # @router.get('/me/timesheets')
# # def my_timesheets(user:User=Depends(employee),db:Session=Depends(get_db)):
# #     _require_cdi(db,user.employee_code)
# #     sheets=db.scalars(select(Timesheet).where(Timesheet.employee_code==user.employee_code).order_by(Timesheet.week_start.desc()).limit(52)).all()
# #     return [_timesheet_out(x) for x in sheets]
# # @router.put('/me/timesheets/{week_start}')
# # def save_my_timesheet(week_start:date,data:TimesheetSaveIn,user:User=Depends(employee),db:Session=Depends(get_db)):
# #     _require_cdi(db,user.employee_code)
# #     if week_start.weekday()!=0: fail(400,"VALIDATION_ERROR","La semaine doit commencer un lundi.")
# #     from .store import lock_domain
# #     lock_domain(db,"timesheet",f"{user.employee_code}:{week_start.isoformat()}")
# #     sheet=db.scalar(select(Timesheet).where(Timesheet.employee_code==user.employee_code,Timesheet.week_start==week_start).with_for_update())
# #     if sheet and sheet.status not in {"DRAFT","RETURNED"}: fail(409,"TIMESHEET_LOCKED","Une feuille soumise ou approuvée ne peut plus être modifiée.")
# #     entries=[{"hours":float(e.hours),"note":(e.note or "").strip()} for e in data.entries]
# #     if not sheet: sheet=Timesheet(employee_code=user.employee_code,week_start=week_start,entries=entries,status="DRAFT");db.add(sheet)
# #     else: sheet.entries=entries;sheet.status="DRAFT";sheet.manager_note=None
# #     db.commit();db.refresh(sheet);return _timesheet_out(sheet)
# # @router.post('/me/timesheets/{week_start}/submit')
# # def submit_my_timesheet(week_start:date,user:User=Depends(employee),db:Session=Depends(get_db)):
# #     _require_cdi(db,user.employee_code)
# #     sheet=db.scalar(select(Timesheet).where(Timesheet.employee_code==user.employee_code,Timesheet.week_start==week_start).with_for_update())
# #     if not sheet: fail(404,"NOT_FOUND","Enregistrez d’abord votre feuille de temps.")
# #     if sheet.status not in {"DRAFT","RETURNED"}: fail(409,"TIMESHEET_LOCKED","Cette feuille a déjà été soumise.")
# #     if sum(float(e.get("hours",0)) for e in sheet.entries)<=0: fail(400,"VALIDATION_ERROR","Saisissez au moins une heure avant de soumettre.")
# #     sheet.status="SUBMITTED";sheet.submitted_at=utcnow();sheet.manager_note=None;db.commit();db.refresh(sheet);return _timesheet_out(sheet)
# # @router.get('/admin/timesheets')
# # def list_timesheets(status:str="SUBMITTED",user:User=Depends(admin),db:Session=Depends(get_db)):
# #     if status not in {"DRAFT","SUBMITTED","RETURNED","APPROVED","ALL"}: fail(400,"VALIDATION_ERROR","Filtre de statut invalide.")
# #     stmt=select(Timesheet).order_by(Timesheet.week_start.desc(),Timesheet.submitted_at.asc())
# #     if status!="ALL": stmt=stmt.where(Timesheet.status==status)
# #     result=[]
# #     for sh in db.scalars(stmt.limit(500)):
# #         result.append(_timesheet_out(sh,db.get(Employee,sh.employee_code)))
# #     return result
# # @router.post('/admin/timesheets/{sheet_id}/approve')
# # def approve_timesheet(sheet_id:UUID,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     sheet=db.scalar(select(Timesheet).where(Timesheet.id==sheet_id).with_for_update())
# #     if not sheet: fail(404,"NOT_FOUND","Timesheet introuvable.")
# #     if sheet.status!="SUBMITTED": fail(409,"INVALID_TIMESHEET_STATE","Seules les feuilles soumises peuvent être validées.")
# #     sheet.status="APPROVED";sheet.approved_at=utcnow();sheet.approved_by=user.id;sheet.manager_note=None
# #     audit(db,user,"TIMESHEET_APPROVED",sheet.employee_code,f"Feuille CDI semaine {sheet.week_start.isoformat()} validée ({sum(float(e.get('hours',0)) for e in sheet.entries)} h)")
# #     db.commit();db.refresh(sheet);return _timesheet_out(sheet,db.get(Employee,sheet.employee_code))
# # @router.post('/admin/timesheets/{sheet_id}/return')
# # def return_timesheet(sheet_id:UUID,data:TimesheetRejectIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     sheet=db.scalar(select(Timesheet).where(Timesheet.id==sheet_id).with_for_update())
# #     if not sheet: fail(404,"NOT_FOUND","Timesheet introuvable.")
# #     if sheet.status!="SUBMITTED": fail(409,"INVALID_TIMESHEET_STATE","Seules les feuilles soumises peuvent être renvoyées.")
# #     sheet.status="RETURNED";sheet.manager_note=data.reason.strip()
# #     audit(db,user,"TIMESHEET_RETURNED",sheet.employee_code,f"Feuille CDI semaine {sheet.week_start.isoformat()} renvoyée : {sheet.manager_note}")
# #     db.commit();db.refresh(sheet);return _timesheet_out(sheet,db.get(Employee,sheet.employee_code))
# # @router.post('/payments',status_code=201)
# # def create_payment(data:PaymentIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from .store import lock_domain
# #     lock_domain(db,"salary",data.employeeCode)
# #     e=db.get(Employee,data.employeeCode)
# #     if not e:fail(404,"NOT_FOUND","Salarié introuvable.")
# #     db.scalar(select(Employee.employee_code).where(Employee.employee_code==data.employeeCode).with_for_update())
# #     b=balance(db,data.employeeCode)
# #     if data.amount>b['due']:fail(422,"AMOUNT_EXCEEDS_DUE","Le montant dépasse le reste à payer.",{"due":b['due']})
# #     p=Payment(employee_code=data.employeeCode,amount=data.amount,note=data.note,created_by=user.id);db.add(p);audit(db,user,"PAYMENT_CREATED",data.employeeCode,f"Paiement {data.amount} Ar");db.commit();db.refresh(p);return payment_out(p,e)
# # def payment_out(p,e):return {"id":str(p.id),"employeeCode":p.employee_code,"employeeName":f"{e.first_name} {e.last_name}" if e else p.employee_code,"amount":p.amount,"note":p.note or "","date":p.created_at.astimezone(TZ).date().isoformat(),"createdAt":iso(p.created_at)}
# # @router.get('/payments')
# # def payments(employeeCode:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     code=employeeCode
# #     stmt=select(Payment).where(Payment.deleted_at.is_(None)).order_by(Payment.created_at.desc())
# #     if code:stmt=stmt.where(Payment.employee_code==code)
# #     return [payment_out(p,db.get(Employee,p.employee_code)) for p in db.scalars(stmt)]
# # @router.delete('/payments/{payment_id}',status_code=204)
# # def soft_delete_payment(payment_id:str,data:dict=Body(...),user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from uuid import UUID
# #     from .models import Payment
# #     try: pid=UUID(payment_id)
# #     except ValueError: fail(404,"NOT_FOUND","Paiement introuvable.")
# #     payment=db.get(Payment,pid)
# #     if not payment or payment.deleted_at is not None: fail(404,"NOT_FOUND","Paiement introuvable.")
# #     reason=str(data.get("reason","")).strip()
# #     if not reason: fail(400,"VALIDATION_ERROR","Le motif de suppression est obligatoire.")
# #     payment.deleted_at=utcnow(); payment.deleted_by=user.id; payment.deletion_reason=reason
# #     audit(db,user,"PAYMENT_SOFT_DELETED",payment.employee_code,f"Paiement {payment.amount} Ar supprimé (soft delete). Motif: {reason}")
# #     db.commit()
# # @router.get('/payments/deleted')
# # def deleted_payments(employeeCode:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
# #     stmt=select(Payment).where(Payment.deleted_at.is_not(None)).order_by(Payment.deleted_at.desc())
# #     if employeeCode: stmt=stmt.where(Payment.employee_code==employeeCode)
# #     result=[]
# #     for payment in db.scalars(stmt):
# #         item=payment_out(payment,db.get(Employee,payment.employee_code)); item.update(deletedAt=iso(payment.deleted_at),deletedBy=str(payment.deleted_by),deletionReason=payment.deletion_reason); result.append(item)
# #     return result
# # @router.get('/me/payments')
# # def my_payments(user:User=Depends(employee),db:Session=Depends(get_db)):
# #     stmt=select(Payment).where(Payment.employee_code==user.employee_code,Payment.deleted_at.is_(None)).order_by(Payment.created_at.desc())
# #     return [payment_out(p,db.get(Employee,p.employee_code)) for p in db.scalars(stmt)]
# # @router.get('/audit-logs')
# # def audit_logs(action:str|None=None,from_:str|None=Query(None,alias='from'),to_:str|None=Query(None,alias='to'),limit:int=Query(200,ge=1,le=1000),user:User=Depends(admin),db:Session=Depends(get_db)):
# #     from .models import AuditLog
# #     stmt=select(AuditLog).order_by(AuditLog.created_at.desc()).limit(limit)
# #     if action:stmt=stmt.where(AuditLog.action==action)
# #     if from_:stmt=stmt.where(AuditLog.created_at>=datetime.fromisoformat(from_.replace('Z','+00:00')))
# #     if to_:stmt=stmt.where(AuditLog.created_at<=datetime.fromisoformat(to_.replace('Z','+00:00')))
# #     return [{"id":str(x.id),"createdAt":iso(x.created_at),"userLabel":x.user_label,"action":x.action,"targetId":x.target_id,"summary":x.summary} for x in db.scalars(stmt)]


# # # from datetime import datetime, date, time, timedelta, timezone
# # # from zoneinfo import ZoneInfo
# # # from math import radians,sin,cos,asin,sqrt
# # # from uuid import UUID
# # # from fastapi import APIRouter, Depends, Query
# # # from fastapi.responses import Response
# # # from pydantic import BaseModel, Field
# # # from sqlalchemy import select, func, and_, or_
# # # from sqlalchemy.orm import Session, selectinload
# # # from .core import get_db, current_user, admin, employee, fail, employee_payload, iso, audit, hash_password, settings
# # # from .models import User, Employee, Workplace, EmployeeWorkplace, Attendance, AttendanceStatus, PunchSource, SalaryRecord, Payment, AppSettings, Role, utcnow
# # # router=APIRouter(tags=["application"])
# # # TZ=ZoneInfo(settings.timezone_name)

# # # def auto_close_attendance_tick(db: Session, now: datetime | None = None) -> bool:
# # #     """Clôture les pointages restés ouverts à 17 h, heure locale, du lundi au vendredi.

# # #     La clôture utilise l'heure planifiée (pas l'heure tardive de reprise du serveur),
# # #     ce qui évite de rémunérer par erreur la soirée ou le week-end après un oubli.
# # #     """
# # #     from .store import lock_domain, remove, emit_after_commit

# # #     current = (now or utcnow()).astimezone(timezone.utc)
# # #     lock_domain(db, "attendance-auto-close", "weekday-17")
# # #     opened = db.scalars(
# # #         select(Attendance).where(Attendance.status == AttendanceStatus.EN_COURS).with_for_update()
# # #     ).all()
# # #     changed = False
# # #     for attendance in opened:
# # #         local_entry = attendance.entry_time.astimezone(TZ)
# # #         # Une session n'est jamais clôturée avant son propre jour ouvré à 17 h.
# # #         cutoff_local = datetime.combine(local_entry.date(), time(17, 0), tzinfo=TZ)
# # #         if local_entry.weekday() >= 5 or local_entry >= cutoff_local:
# # #             continue
# # #         cutoff_utc = cutoff_local.astimezone(timezone.utc)
# # #         if current < cutoff_utc:
# # #             continue
# # #         minutes = worked_minutes_between(attendance.entry_time, cutoff_utc)
# # #         workday = local_entry.date()
# # #         amount = calculate_daily_salary(db, attendance.employee_code, workday, minutes)
# # #         attendance.exit_time = cutoff_utc
# # #         attendance.status = AttendanceStatus.TERMINEE
# # #         attendance.worked_minutes = minutes
# # #         attendance.daily_salary = amount
# # #         # Le modèle ne possède pas encore de source AUTO dédiée; EMPLOYEE conserve
# # #         # la compatibilité de l'énumération actuelle. La session est clôturée serveur.
# # #         attendance.exit_source = PunchSource.EMPLOYEE
# # #         cumulative = int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount), 0)).where(
# # #             SalaryRecord.employee_code == attendance.employee_code
# # #         )) or 0)
# # #         db.add(SalaryRecord(
# # #             attendance_id=attendance.id,
# # #             employee_code=attendance.employee_code,
# # #             date=workday,
# # #             minutes=minutes,
# # #             amount=amount,
# # #             cumulative_salary=cumulative + amount,
# # #         ))
# # #         remove(db, "attendance_tracking", str(attendance.id))
# # #         changed = True
# # #     if changed:
# # #         emit_after_commit(db, {"type": "attendance.updated"})
# # #     return changed
# # # class EmployeeCreate(BaseModel): employeeCode:str; firstName:str; lastName:str; email:str|None=None; phone:str|None=None; position:str|None=""; hireDate:date|None=None; address:str|None=None; baseDailySalary:int=Field(ge=0); departmentIds:list[str]=Field(min_length=1); password:str=Field(min_length=6)
# # # class EmployeePatch(BaseModel): firstName:str|None=None; lastName:str|None=None; email:str|None=None; phone:str|None=None; position:str|None=None; hireDate:date|None=None; address:str|None=None; baseDailySalary:int|None=Field(default=None,ge=0); departmentIds:list[str]|None=None
# # # class ActiveIn(BaseModel): active:bool
# # # class PasswordUpdate(BaseModel): newPassword:str=Field(min_length=6)
# # # class WorkplaceIn(BaseModel): name:str; latitude:float=Field(ge=-90,le=90); longitude:float=Field(ge=-180,le=180); radiusMeters:int=Field(default=100,ge=1,le=100000); geofencingEnabled:bool=True
# # # class WorkplacePatch(BaseModel): name:str|None=None; latitude:float|None=Field(default=None,ge=-90,le=90); longitude:float|None=Field(default=None,ge=-180,le=180); radiusMeters:int|None=Field(default=None,ge=1,le=100000); geofencingEnabled:bool|None=None
# # # class Location(BaseModel): latitude:float=Field(ge=-90,le=90); longitude:float=Field(ge=-180,le=180); altitude:float|None=None; accuracy:float=Field(default=0,ge=0); address:str|None=None
# # # class ClockIn(BaseModel): workplaceId:UUID; location:Location
# # # class ClockOut(BaseModel): location:Location
# # # class AdminClockIn(BaseModel): employeeCode:str=Field(min_length=1,max_length=30); workplaceId:UUID
# # # class AdminClockOut(BaseModel): exitTime:datetime|None=None
# # # class PaymentIn(BaseModel): employeeCode:str; amount:int=Field(gt=0); note:str|None=None
# # # class SettingsIn(BaseModel): dailySalary:int|None=Field(default=None,ge=0); normalWorkMinutes:int|None=Field(default=None,gt=0,le=1440); toleranceMinutes:int|None=Field(default=None,ge=0); normalEntryTime:str|None=None; presenceCheckEnabled:bool|None=None; presenceCheckIntervalMinutes:int|None=Field(default=None,ge=15,le=720); companyName:str|None=None; companyAddress:str|None=None; companyPhone:str|None=None; companyEmail:str|None=None; companyNif:str|None=None; companyStat:str|None=None; defaultTaxRate:float|None=Field(default=None,ge=0,le=100); documentFooter:str|None=None

# # # def workplace_out(w): return {"id":str(w.id),"name":w.name,"latitude":float(w.latitude),"longitude":float(w.longitude),"radiusMeters":w.radius_meters,"geofencingEnabled":w.geofencing_enabled}
# # # def haversine(lat1,lon1,lat2,lon2):
# # #     r=6371000; a=radians(lat2-lat1); b=radians(lon2-lon1); h=sin(a/2)**2+cos(radians(lat1))*cos(radians(lat2))*sin(b/2)**2
# # #     return 2*r*asin(sqrt(h))
# # # def day_bounds(now=None):
# # #     here=(now or utcnow()).astimezone(TZ); start=datetime.combine(here.date(),time.min,TZ).astimezone(timezone.utc); return here.date(),start,start+timedelta(days=1)
# # # def worked_minutes_between(start: datetime, end: datetime) -> int:
# # #     """Minutes écoulées moins le chevauchement avec la pause fixe 12:00–13:00 locale."""
# # #     if start.tzinfo is None:
# # #         start = start.replace(tzinfo=timezone.utc)
# # #     if end.tzinfo is None:
# # #         end = end.replace(tzinfo=timezone.utc)
# # #     start_utc, end_utc = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
# # #     elapsed = max(0, (end_utc - start_utc).total_seconds())
# # #     cursor = start_utc.astimezone(TZ).date()
# # #     last_day = end_utc.astimezone(TZ).date()
# # #     lunch_seconds = 0
# # #     while cursor <= last_day:
# # #         if cursor.weekday() < 5:
# # #             lunch_start = datetime.combine(cursor, time(12, 0), tzinfo=TZ).astimezone(timezone.utc)
# # #             lunch_end = datetime.combine(cursor, time(13, 0), tzinfo=TZ).astimezone(timezone.utc)
# # #             lunch_seconds += max(0, (min(end_utc, lunch_end) - max(start_utc, lunch_start)).total_seconds())
# # #         cursor += timedelta(days=1)
# # #     return max(0, round((elapsed - lunch_seconds) / 60))

# # # def clamp_employee_exit_to_schedule(start: datetime, end: datetime) -> datetime:
# # #     """Pour une sortie tardive, ne jamais compter après 17 h le jour ouvré de l'entrée."""
# # #     local_start = start.astimezone(TZ)
# # #     local_end = end.astimezone(TZ)
# # #     cutoff = datetime.combine(local_start.date(), time(17, 0), tzinfo=TZ)
# # #     if local_start.weekday() < 5 and local_start < cutoff and local_end >= cutoff:
# # #         return cutoff.astimezone(timezone.utc)
# # #     return end
# # # def gps(w,loc):
# # #     distance=round(haversine(float(w.latitude),float(w.longitude),loc.latitude,loc.longitude),1); within=distance<=w.radius_meters
# # #     return {"employeeLatitude":loc.latitude,"employeeLongitude":loc.longitude,"departmentLatitude":float(w.latitude),"departmentLongitude":float(w.longitude),"withinRadius":within,"distance":distance,"radiusMeters":w.radius_meters}
# # # def att_out(a,db,with_names=False):
# # #     emp=db.get(Employee,a.employee_code); w=db.get(Workplace,a.workplace_id) if a.workplace_id else None
# # #     from .store import rows
# # #     site=next((x for x in rows(db,"sites") if x.get("id")==str(a.site_id)),None) if a.site_id else None
# # #     result={"id":str(a.id),"employeeCode":a.employee_code,"workDate":a.entry_time.astimezone(TZ).date().isoformat(),"workplaceId":str(a.workplace_id) if a.workplace_id else None,"departmentName":a.department_name,"siteId":str(a.site_id) if a.site_id else None,"status":a.status.value,"entryTime":iso(a.entry_time),"exitTime":iso(a.exit_time),"workedMinutes":a.worked_minutes,"dailySalary":a.daily_salary,"entrySource":a.entry_source.value,"exitSource":a.exit_source.value if a.exit_source else None,"entryLocation":a.entry_location,"exitLocation":a.exit_location,"entryGpsCheck":a.entry_gps_check,"exitGpsCheck":a.exit_gps_check}
# # #     if with_names: result.update(employeeName=f"{emp.first_name} {emp.last_name}" if emp else "",siteName=site.get("name") if site else None)
# # #     return result
# # # def balance(db,code):
# # #     earned=db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==code)) or 0
# # #     paid=db.scalar(select(func.coalesce(func.sum(Payment.amount),0)).where(Payment.employee_code==code)) or 0
# # #     return {"earned":int(earned),"paid":int(paid),"due":int(earned-paid)}
# # # def ensure_employee_access(user,code):
# # #     if user.role==Role.employee and user.employee_code!=code: fail(403,"FORBIDDEN","Accès réservé à vos données.")

# # # def parse_uuid(value,label="identifiant"):
# # #     try:return UUID(str(value))
# # #     except (ValueError,TypeError,AttributeError):fail(400,"VALIDATION_ERROR",f"Le {label} est invalide.")

# # # def check_workplace(db,code,wid):
# # #     try: parsed=UUID(str(wid))
# # #     except (ValueError,TypeError,AttributeError): fail(400,"VALIDATION_ERROR","Identifiant du lieu invalide.")
# # #     w=db.get(Workplace,parsed)
# # #     if not w: fail(404,"NOT_FOUND","Lieu de travail introuvable.")
# # #     if not db.get(Employee,code) or not any(str(x.id)==str(w.id) for x in db.get(Employee,code).workplaces): fail(422,"DEPARTMENT_NOT_ALLOWED","Vous n'êtes pas autorisé à pointer sur ce lieu.")
# # #     return w

# # # def calculate_daily_salary(db,code,work_date,minutes):
# # #     e=db.get(Employee,code); st=work_date
# # #     prev=db.scalars(select(SalaryRecord.minutes).where(SalaryRecord.employee_code==code,SalaryRecord.date==st)).all(); all_minutes=sum(prev)+minutes
# # #     cfg=db.get(AppSettings,1); normal=cfg.normal_work_minutes if cfg else 480
# # #     from math import floor
# # #     total=floor(e.base_daily_salary*min(all_minutes,normal)/normal+0.5) if normal else 0
# # #     previously=sum(db.scalars(select(SalaryRecord.amount).where(SalaryRecord.employee_code==code,SalaryRecord.date==st)).all())
# # #     return max(0,total-previously)

# # # @router.get('/employees')
# # # def employees(active:bool|None=None,q:str|None=None,departmentId:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
# # #     stmt=select(Employee).options(selectinload(Employee.workplaces)).order_by(Employee.last_name,Employee.first_name)
# # #     if active is not None: stmt=stmt.where(Employee.active==active)
# # #     if q: stmt=stmt.where((Employee.first_name.ilike(f"%{q}%"))|(Employee.last_name.ilike(f"%{q}%"))|(Employee.employee_code.ilike(f"%{q}%")))
# # #     if departmentId: stmt=stmt.join(Employee.workplaces).where(Workplace.id==parse_uuid(departmentId,"lieu de travail"))
# # #     return [employee_payload(e,db) for e in db.scalars(stmt).unique()]
# # # @router.get('/employees/{code}')
# # # def get_employee(code:str,user:User=Depends(current_user),db:Session=Depends(get_db)):
# # #     ensure_employee_access(user,code); e=db.scalar(select(Employee).options(selectinload(Employee.workplaces)).where(Employee.employee_code==code))
# # #     if not e: fail(404,"NOT_FOUND","Salarié introuvable.")
# # #     return employee_payload(e,db)
# # # @router.get('/me/employee')
# # # def my_employee(user:User=Depends(employee),db:Session=Depends(get_db)): return get_employee(user.employee_code,user,db)
# # # @router.post('/employees',status_code=201)
# # # def create_employee(data:EmployeeCreate,user:User=Depends(admin),db:Session=Depends(get_db)):
# # #     code=data.employeeCode.strip()
# # #     if not code or len(code)>30: fail(400,"VALIDATION_ERROR","L'identifiant salarié est obligatoire et limité à 30 caractères.")
# # #     if not data.firstName.strip() or not data.lastName.strip(): fail(400,"VALIDATION_ERROR","Le prénom et le nom sont obligatoires.")
# # #     if db.scalar(select(Employee.employee_code).where(func.lower(Employee.employee_code)==code.lower())): fail(409,"EMPLOYEE_CODE_TAKEN","Cet identifiant est déjà utilisé par un autre salarié.")
# # #     ws=[]
# # #     for wid in data.departmentIds:
# # #         w=db.get(Workplace,parse_uuid(wid,"lieu de travail"))
# # #         if not w: fail(400,"VALIDATION_ERROR","Un lieu de travail est invalide.")
# # #         ws.append(w)
# # #     email=data.email.strip().lower() if data.email and data.email.strip() else None
# # #     if email and db.scalar(select(User.id).where(func.lower(User.email)==email)): fail(409,"EMAIL_TAKEN","Cette adresse e-mail est déjà utilisée.")
# # #     e=Employee(employee_code=code,first_name=data.firstName.strip(),last_name=data.lastName.strip(),email=email,phone=data.phone,position=data.position or "",hire_date=data.hireDate,address=data.address,base_daily_salary=data.baseDailySalary,workplaces=ws)
# # #     db.add(e); db.flush(); db.add(User(role=Role.employee,employee_code=code,email=email,password_hash=hash_password(data.password))); audit(db,user,"EMPLOYEE_CREATED",code,f"Salarié {e.first_name} {e.last_name} ({code}) créé"); db.commit(); return employee_payload(e,db)
# # # @router.patch('/employees/{code}')
# # # def patch_employee(code:str,data:EmployeePatch,user:User=Depends(admin),db:Session=Depends(get_db)):
# # #     from .store import lock_domain
# # #     lock_domain(db,"employees",code)
# # #     e=db.get(Employee,code)
# # #     if not e: fail(404,"NOT_FOUND","Salarié introuvable.")
# # #     account=db.scalar(select(User).where(User.employee_code==code))
# # #     fields=data.model_fields_set
# # #     for field,key in [("firstName","first_name"),("lastName","last_name"),("email","email"),("phone","phone"),("position","position"),("hireDate","hire_date"),("address","address"),("baseDailySalary","base_daily_salary")]:
# # #         if field in fields:
# # #             v=getattr(data,field)
# # #             if field in ("firstName","lastName") and (v is None or not v.strip()): fail(400,"VALIDATION_ERROR","Le prénom et le nom ne peuvent pas être vides.")
# # #             if field=="baseDailySalary" and v is None: fail(400,"VALIDATION_ERROR","Le salaire journalier ne peut pas être nul.")
# # #             if field=="email":
# # #                 email=v.strip().lower() if v and v.strip() else None
# # #                 if email and db.scalar(select(User.id).where(func.lower(User.email)==email,User.id!=account.id if account else True)): fail(409,"EMAIL_TAKEN","Cette adresse e-mail est déjà utilisée.")
# # #                 e.email=email
# # #                 if account: account.email=email
# # #             else: setattr(e,key,v.strip() if field in ("firstName","lastName") else (v or "" if field=="position" else v))
# # #     if "departmentIds" in fields:
# # #         if data.departmentIds is None: fail(400,"VALIDATION_ERROR","Au moins un lieu de travail est requis.")
# # #         if not data.departmentIds: fail(400,"VALIDATION_ERROR","Au moins un lieu de travail est requis.")
# # #         selected=[db.get(Workplace,parse_uuid(i,"lieu de travail")) for i in data.departmentIds]
# # #         if any(w is None for w in selected): fail(400,"VALIDATION_ERROR","Un lieu de travail est invalide.")
# # #         e.workplaces=selected
# # #     audit(db,user,"EMPLOYEE_UPDATED",code,"Fiche salarié modifiée");db.commit();return employee_payload(e,db)
# # # @router.patch('/employees/{code}/active',status_code=204)
# # # def active_employee(code:str,data:ActiveIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# # #     from .store import lock_domain
# # #     lock_domain(db,"employees",code)
# # #     e=db.get(Employee,code); u=db.scalar(select(User).where(User.employee_code==code))
# # #     if not e or not u:fail(404,"NOT_FOUND","Salarié introuvable.")
# # #     e.active=data.active;u.active=data.active;u.token_version+=1
# # #     if not data.active: db.execute(__import__('sqlalchemy').update(__import__('app.models',fromlist=['RefreshToken']).RefreshToken).where(__import__('app.models',fromlist=['RefreshToken']).RefreshToken.user_id==u.id).values(revoked_at=utcnow()))
# # #     audit(db,user,"EMPLOYEE_ENABLED" if data.active else "EMPLOYEE_DISABLED",code,"Statut du salarié modifié");uid=str(u.id);db.commit()
# # #     if not data.active:
# # #         from .store import emit_after_commit
# # #         emit_after_commit(db,{"type":"session.revoked"},{uid})
# # # @router.put('/employees/{code}/password',status_code=204)
# # # def employee_password(code:str,data:PasswordUpdate,user:User=Depends(admin),db:Session=Depends(get_db)):
# # #     from .store import lock_domain
# # #     lock_domain(db,"employees",code)
# # #     u=db.scalar(select(User).where(User.employee_code==code))
# # #     if not u:fail(404,"NOT_FOUND","Salarié introuvable.")
# # #     u.password_hash=hash_password(data.newPassword);u.token_version+=1
# # #     from .models import RefreshToken
# # #     db.execute(__import__('sqlalchemy').update(RefreshToken).where(RefreshToken.user_id==u.id).values(revoked_at=utcnow()))
# # #     audit(db,user,"EMPLOYEE_PASSWORD_CHANGED",code,"Mot de passe de salarié modifié");uid=str(u.id);db.commit()
# # #     from .store import emit_after_commit
# # #     emit_after_commit(db,{"type":"session.revoked"},{uid})
# # # @router.delete('/employees/{code}',status_code=204)
# # # def delete_employee(code:str,user:User=Depends(admin),db:Session=Depends(get_db)):
# # #     from .store import lock_domain
# # #     lock_domain(db,"employees",code)
# # #     e=db.get(Employee,code)
# # #     if not e:fail(404,"NOT_FOUND","Salarié introuvable.")
# # #     if db.scalar(select(Attendance.id).where(Attendance.employee_code==code).limit(1)) or db.scalar(select(Payment.id).where(Payment.employee_code==code).limit(1)):fail(409,"HAS_HISTORY","Ce salarié possède un historique. Désactivez-le plutôt.")
# # #     u=db.scalar(select(User).where(User.employee_code==code))
# # #     if u:
# # #         from .store import rows,save,remove
# # #         uid=str(u.id)
# # #         for chat in rows(db,"chats"):
# # #             if chat.get("directUserId")==uid:
# # #                 chat_id=str(chat.get("id"))
# # #                 for m in rows(db,"messages"):
# # #                     if m.get("chatId")==chat_id: remove(db,"messages",str(m.get("id")))
# # #                 for r in rows(db,"reads"):
# # #                     if r.get("chatId")==chat_id: remove(db,"reads",f"{chat_id}:{r.get('userId')}")
# # #                 remove(db,"chats",chat_id)
# # #             elif uid in chat.get("memberIds",[]):
# # #                 chat["memberIds"]=[x for x in chat.get("memberIds",[]) if x!=uid];save(db,"chats",chat,str(chat["id"]))
# # #         for domain in ("site_members","leaves","attendance_tracking"):
# # #             for item in rows(db,domain):
# # #                 if item.get("employeeCode")==code or (domain=="attendance_tracking" and item.get("employeeCode")==code):remove(db,domain,str(item.get("id") or item.get("attendanceId")))
# # #     else: uid=None
# # #     audit(db,user,"EMPLOYEE_DELETED",code,f"Salarié {e.first_name} {e.last_name} ({code}) supprimé");db.delete(e);db.commit()
# # #     if uid:
# # #         from .store import emit_after_commit
# # #         emit_after_commit(db,{"type":"session.revoked"},{uid})
# # # @router.get('/employees/{code}/balance')
# # # def employee_balance(code:str,user:User=Depends(current_user),db:Session=Depends(get_db)):ensure_employee_access(user,code);return balance(db,code)
# # # @router.get('/me/balance')
# # # def my_balance(user:User=Depends(employee),db:Session=Depends(get_db)):return balance(db,user.employee_code)

# # # @router.get('/workplaces')
# # # def workplaces(user:User=Depends(current_user),db:Session=Depends(get_db)):return [workplace_out(w) for w in db.scalars(select(Workplace).order_by(Workplace.name))]
# # # @router.post('/workplaces',status_code=201)
# # # def create_workplace(data:WorkplaceIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# # #     w=Workplace(name=data.name,latitude=data.latitude,longitude=data.longitude,radius_meters=data.radiusMeters,geofencing_enabled=data.geofencingEnabled);db.add(w);db.flush();audit(db,user,"WORKPLACE_CREATED",w.id,w.name);db.commit();return workplace_out(w)
# # # @router.patch('/workplaces/{wid}')
# # # def update_workplace(wid:str,data:WorkplacePatch,user:User=Depends(admin),db:Session=Depends(get_db)):
# # #     from .store import lock_domain
# # #     lock_domain(db,"workplaces",wid)
# # #     w=db.get(Workplace,parse_uuid(wid,"lieu de travail"));
# # #     if not w:fail(404,"NOT_FOUND","Lieu de travail introuvable.")
# # #     for src,dst in [("name","name"),("latitude","latitude"),("longitude","longitude"),("radiusMeters","radius_meters"),("geofencingEnabled","geofencing_enabled")]:
# # #         if src in data.model_fields_set:
# # #             value=getattr(data,src)
# # #             if value is None: fail(400,"VALIDATION_ERROR",f"Le champ {src} ne peut pas être nul.")
# # #             if src=="name" and not value.strip(): fail(400,"VALIDATION_ERROR","Le nom du lieu est obligatoire.")
# # #             setattr(w,dst,value.strip() if src=="name" else value)
# # #     audit(db,user,"WORKPLACE_UPDATED",w.id,w.name);db.commit();return workplace_out(w)
# # # @router.delete('/workplaces/{wid}',status_code=204)
# # # def delete_workplace(wid:str,user:User=Depends(admin),db:Session=Depends(get_db)):
# # #     from .store import lock_domain,rows,save
# # #     lock_domain(db,"workplaces",wid)
# # #     w=db.get(Workplace,parse_uuid(wid,"lieu de travail"));
# # #     if not w:fail(404,"NOT_FOUND","Lieu de travail introuvable.")
# # #     for site in rows(db,"sites"):
# # #         if site.get("workplaceId")==str(w.id): site["workplaceId"]=None;save(db,"sites",site,str(site["id"]))
# # #     audit(db,user,"WORKPLACE_DELETED",w.id,w.name);db.delete(w);db.commit()
# # # @router.get('/settings')
# # # def get_settings(user:User=Depends(current_user),db:Session=Depends(get_db)):
# # #     s=db.get(AppSettings,1)
# # #     if not s:return {"dailySalary":20000,"normalWorkMinutes":480,"toleranceMinutes":10,"normalEntryTime":"08:00","presenceCheckEnabled":True,"presenceCheckIntervalMinutes":60,"companyName":"","companyAddress":"","companyPhone":"","companyEmail":"","companyNif":"","companyStat":"","defaultTaxRate":0,"documentFooter":""}
# # #     return settings_out(s)
# # # def settings_out(s):return {"dailySalary":s.daily_salary,"normalWorkMinutes":s.normal_work_minutes,"toleranceMinutes":s.tolerance_minutes,"normalEntryTime":s.normal_entry_time,"presenceCheckEnabled":s.presence_check_enabled,"presenceCheckIntervalMinutes":s.presence_check_interval_minutes,"companyName":s.company_name or "","companyAddress":s.company_address or "","companyPhone":s.company_phone or "","companyEmail":s.company_email or "","companyNif":s.company_nif or "","companyStat":s.company_stat or "","defaultTaxRate":float(s.default_tax_rate or 0),"documentFooter":s.document_footer or ""}
# # # @router.put('/settings')
# # # def put_settings(data:SettingsIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# # #     s=db.get(AppSettings,1) or AppSettings(id=1);db.add(s)
# # #     for a,b in [("dailySalary","daily_salary"),("normalWorkMinutes","normal_work_minutes"),("toleranceMinutes","tolerance_minutes"),("normalEntryTime","normal_entry_time"),("presenceCheckEnabled","presence_check_enabled"),("presenceCheckIntervalMinutes","presence_check_interval_minutes"),("companyName","company_name"),("companyAddress","company_address"),("companyPhone","company_phone"),("companyEmail","company_email"),("companyNif","company_nif"),("companyStat","company_stat"),("defaultTaxRate","default_tax_rate"),("documentFooter","document_footer")]:
# # #         if a in data.model_fields_set:
# # #             value=getattr(data,a)
# # #             if value is None and not (a.startswith("company") or a=="documentFooter"):
# # #                 fail(400,"VALIDATION_ERROR",f"Le champ {a} ne peut pas être nul.")
# # #             if a=="normalEntryTime" and value is not None:
# # #                 try: datetime.strptime(value,"%H:%M")
# # #                 except ValueError: fail(400,"VALIDATION_ERROR","Heure d'entrée invalide (HH:mm).")
# # #             if a.startswith("company") or a=="documentFooter": value=value or ""
# # #             setattr(s,b,value)
# # #     audit(db,user,"SETTINGS_UPDATED",1,"Paramètres modifiés");db.commit();return settings_out(s)

# # # @router.post('/attendance/clock-in')
# # # def clock_in(data:ClockIn,user:User=Depends(employee),db:Session=Depends(get_db)):
# # #     code=user.employee_code
# # #     from .store import lock_domain
# # #     lock_domain(db,"attendance",code)
# # #     if db.scalar(select(Attendance.id).where(Attendance.employee_code==code,Attendance.status==AttendanceStatus.EN_COURS)):fail(409,"ALREADY_CLOCKED_IN","Vous avez déjà un pointage en cours.")
# # #     w=check_workplace(db,code,data.workplaceId);check=gps(w,data.location)
# # #     if w.geofencing_enabled and not check['withinRadius']:fail(422,"GPS_OUT_OF_RANGE","Pointage refusé — vous êtes en dehors du rayon autorisé.",{"distance":check['distance'],"radiusMeters":w.radius_meters})
# # #     at=Attendance(employee_code=code,workplace_id=w.id,department_name=w.name,status=AttendanceStatus.EN_COURS,entry_time=utcnow(),entry_source=PunchSource.EMPLOYEE,entry_location=data.location.model_dump(),entry_gps_check=check)
# # #     from .sites_api import _effective_site_id
# # #     site_id=_effective_site_id(db,w.id,at.entry_time,None)
# # #     if site_id:
# # #         try: at.site_id=UUID(site_id)
# # #         except (ValueError,TypeError): pass
# # #     db.add(at);db.commit();db.refresh(at)
# # #     from .store import emit_after_commit
# # #     emit_after_commit(db,{"type":"attendance.updated"})
# # #     return {"attendance":att_out(at,db),"gpsCheck":check}
# # # @router.post('/attendance/clock-out')
# # # def clock_out(data:ClockOut,user:User=Depends(employee),db:Session=Depends(get_db)):
# # #     from .store import lock_domain
# # #     lock_domain(db,"attendance",user.employee_code)
# # #     at=db.scalar(select(Attendance).where(Attendance.employee_code==user.employee_code,Attendance.status==AttendanceStatus.EN_COURS).with_for_update())
# # #     if not at:fail(409,"NO_OPEN_SESSION","Aucun pointage en cours.")
# # #     w=db.get(Workplace,at.workplace_id) if at.workplace_id else None; check=gps(w,data.location) if w else {"withinRadius":True,"distance":0,"radiusMeters":0,"location":data.location.model_dump()}
# # #     now=clamp_employee_exit_to_schedule(at.entry_time,utcnow());mins=worked_minutes_between(at.entry_time,now);workday=at.entry_time.astimezone(TZ).date();amount=calculate_daily_salary(db,user.employee_code,workday,mins)
# # #     at.exit_time=now;at.status=AttendanceStatus.TERMINEE;at.worked_minutes=mins;at.daily_salary=amount;at.exit_source=PunchSource.EMPLOYEE;at.exit_location=data.location.model_dump();at.exit_gps_check=check
# # #     prev=int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==user.employee_code)) or 0);db.add(SalaryRecord(attendance_id=at.id,employee_code=user.employee_code,date=workday,minutes=mins,amount=amount,cumulative_salary=prev+amount))
# # #     from .store import emit_after_commit, remove
# # #     remove(db,"attendance_tracking",str(at.id))
# # #     db.commit()
# # #     emit_after_commit(db,{"type":"attendance.updated"})
# # #     return {"workedMinutes":mins,"dailySalary":amount,"gpsCheck":check}
# # # @router.get('/me/attendance/today')
# # # def today_att(user:User=Depends(employee),db:Session=Depends(get_db)):
# # #     d,start,end=day_bounds()
# # #     rows=db.scalars(select(Attendance).where(
# # #         Attendance.employee_code==user.employee_code,
# # #         or_(and_(Attendance.entry_time>=start,Attendance.entry_time<end), Attendance.status==AttendanceStatus.EN_COURS)
# # #     ).order_by(Attendance.entry_time)).all()
# # #     return [att_out(a,db) for a in rows]
# # # @router.get('/me/attendance')
# # # def my_att(limit:int=Query(60,ge=1,le=300),user:User=Depends(employee),db:Session=Depends(get_db)):
# # #     rows=db.scalars(select(Attendance).where(Attendance.employee_code==user.employee_code).order_by(Attendance.entry_time.desc()).limit(limit)).all();return [att_out(a,db) for a in rows]
# # # @router.get('/attendance')
# # # def list_att(date_:str|None=Query(None,alias='date'),from_:str|None=Query(None,alias='from'),to_:str|None=Query(None,alias='to'),employeeCode:str|None=None,siteId:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
# # #     stmt=select(Attendance).order_by(Attendance.entry_time.desc())
# # #     def valid_day(v,label):
# # #         try:return date.fromisoformat(v)
# # #         except (ValueError,TypeError):fail(400,"VALIDATION_ERROR",f"La date {label} est invalide.")
# # #     if date_:
# # #         target=valid_day(date_,"date"); ds=datetime.combine(target,time.min,TZ).astimezone(timezone.utc); de=ds+timedelta(days=1);stmt=stmt.where(Attendance.entry_time>=ds,Attendance.entry_time<de)
# # #     if from_:
# # #         target=valid_day(from_,"from"); ds=datetime.combine(target,time.min,TZ).astimezone(timezone.utc);stmt=stmt.where(Attendance.entry_time>=ds)
# # #     if to_:
# # #         target=valid_day(to_,"to"); de=datetime.combine(target+timedelta(days=1),time.min,TZ).astimezone(timezone.utc);stmt=stmt.where(Attendance.entry_time<de)
# # #     if employeeCode:stmt=stmt.where(Attendance.employee_code==employeeCode)
# # #     if siteId:
# # #         try: site_uuid=UUID(siteId)
# # #         except (ValueError,TypeError):fail(400,"VALIDATION_ERROR","Identifiant chantier invalide.")
# # #         stmt=stmt.where(Attendance.site_id==site_uuid)
# # #     return [att_out(a,db,True) for a in db.scalars(stmt.order_by(None).order_by(Attendance.entry_time.asc()))]
# # # @router.post('/admin/attendance/clock-in')
# # # def admin_clock_in(data:AdminClockIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# # #     code=data.employeeCode.strip(); emp=db.get(Employee,code)
# # #     if not emp:fail(404,"NOT_FOUND","Salarié introuvable.")
# # #     if not emp.active:fail(422,"ACCOUNT_DISABLED","Ce salarié est désactivé.")
# # #     from .store import lock_domain
# # #     lock_domain(db,"attendance",code)
# # #     w=db.get(Workplace,data.workplaceId)
# # #     if not w:fail(404,"NOT_FOUND","Lieu de travail introuvable.")
# # #     if db.scalar(select(Attendance.id).where(Attendance.employee_code==code,Attendance.status==AttendanceStatus.EN_COURS)):fail(409,"ALREADY_CLOCKED_IN","Ce salarié a déjà un pointage en cours.")
# # #     a=Attendance(employee_code=code,workplace_id=w.id,department_name=w.name,entry_time=utcnow(),entry_source=PunchSource.ADMIN)
# # #     from .store import emit_after_commit
# # #     from .sites_api import _effective_site_id
# # #     site_id=_effective_site_id(db,w.id,a.entry_time,None)
# # #     if site_id:
# # #         try:a.site_id=UUID(site_id)
# # #         except (ValueError,TypeError):pass
# # #     db.add(a);db.flush();audit(db,user,"ATTENDANCE_CREATED",a.id,f"Pointage démarré à distance pour {emp.first_name} {emp.last_name} ({w.name})");attendance_id=str(a.id);db.commit();emit_after_commit(db,{"type":"attendance.updated"});return {"id":attendance_id}
# # # @router.post('/admin/attendance/{aid}/clock-out')
# # # def admin_clock_out(aid:UUID,data:AdminClockOut,user:User=Depends(admin),db:Session=Depends(get_db)):
# # #     a=db.get(Attendance,aid);
# # #     if not a:fail(404,"NOT_FOUND","Pointage introuvable.")
# # #     from .store import lock_domain
# # #     lock_domain(db,"attendance",a.employee_code)
# # #     a=db.scalar(select(Attendance).where(Attendance.id==aid).with_for_update())
# # #     if a.status!=AttendanceStatus.EN_COURS:fail(409,"ALREADY_FINISHED","Ce pointage est déjà terminé.")
# # #     exit_time=data.exitTime or utcnow()
# # #     if exit_time.tzinfo is None: exit_time=exit_time.replace(tzinfo=TZ)
# # #     if exit_time<a.entry_time or exit_time>utcnow():fail(400,"VALIDATION_ERROR","Heure de sortie invalide.")
# # #     mins=worked_minutes_between(a.entry_time,exit_time);d=a.entry_time.astimezone(TZ).date();amount=calculate_daily_salary(db,a.employee_code,d,mins);a.exit_time=exit_time;a.status=AttendanceStatus.TERMINEE;a.worked_minutes=mins;a.daily_salary=amount;a.exit_source=PunchSource.ADMIN
# # #     prev=int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==a.employee_code)) or 0);db.add(SalaryRecord(attendance_id=a.id,employee_code=a.employee_code,date=d,minutes=mins,amount=amount,cumulative_salary=prev+amount));audit(db,user,"ATTENDANCE_UPDATED",a.id,"Pointage arrêté à distance")
# # #     from .store import emit_after_commit, remove
# # #     remove(db,"attendance_tracking",str(a.id))
# # #     db.commit()
# # #     emit_after_commit(db,{"type":"attendance.updated"})
# # #     return {"workedMinutes":mins,"dailySalary":amount}
# # # @router.get('/me/salary')
# # # def my_salary(user:User=Depends(employee),db:Session=Depends(get_db)):
# # #     rows=db.scalars(select(SalaryRecord).where(SalaryRecord.employee_code==user.employee_code).order_by(SalaryRecord.created_at.desc())).all();bal=balance(db,user.employee_code);return {"records":[{"id":str(r.id),"employeeCode":r.employee_code,"attendanceId":str(r.attendance_id),"workDate":r.date.isoformat(),"workedMinutes":r.minutes,"dailySalary":r.amount,"cumulativeSalary":r.cumulative_salary,"createdAt":iso(r.created_at)} for r in rows],**bal,"totalMinutes":sum(r.minutes for r in rows)}
# # # @router.get('/salary/summary')
# # # def salary_summary(user:User=Depends(admin),db:Session=Depends(get_db)):
# # #     result=[]; totals={"earned":0,"paid":0,"due":0}
# # #     for e in db.scalars(select(Employee).order_by(Employee.last_name,Employee.first_name)):
# # #         b=balance(db,e.employee_code);result.append({"employee":employee_payload(e,db),**b});
# # #         for k in totals:totals[k]+=b[k]
# # #     return {"rows":result,"totals":totals}
# # # @router.post('/payments',status_code=201)
# # # def create_payment(data:PaymentIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# # #     from .store import lock_domain
# # #     lock_domain(db,"salary",data.employeeCode)
# # #     e=db.get(Employee,data.employeeCode)
# # #     if not e:fail(404,"NOT_FOUND","Salarié introuvable.")
# # #     db.scalar(select(Employee.employee_code).where(Employee.employee_code==data.employeeCode).with_for_update())
# # #     b=balance(db,data.employeeCode)
# # #     if data.amount>b['due']:fail(422,"AMOUNT_EXCEEDS_DUE","Le montant dépasse le reste à payer.",{"due":b['due']})
# # #     p=Payment(employee_code=data.employeeCode,amount=data.amount,note=data.note,created_by=user.id);db.add(p);audit(db,user,"PAYMENT_CREATED",data.employeeCode,f"Paiement {data.amount} Ar");db.commit();db.refresh(p);return payment_out(p,e)
# # # def payment_out(p,e):return {"id":str(p.id),"employeeCode":p.employee_code,"employeeName":f"{e.first_name} {e.last_name}" if e else p.employee_code,"amount":p.amount,"note":p.note or "","date":p.created_at.astimezone(TZ).date().isoformat(),"createdAt":iso(p.created_at)}
# # # @router.get('/payments')
# # # def payments(employeeCode:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
# # #     code=employeeCode
# # #     stmt=select(Payment).order_by(Payment.created_at.desc())
# # #     if code:stmt=stmt.where(Payment.employee_code==code)
# # #     return [payment_out(p,db.get(Employee,p.employee_code)) for p in db.scalars(stmt)]
# # # @router.get('/me/payments')
# # # def my_payments(user:User=Depends(employee),db:Session=Depends(get_db)):
# # #     stmt=select(Payment).where(Payment.employee_code==user.employee_code).order_by(Payment.created_at.desc())
# # #     return [payment_out(p,db.get(Employee,p.employee_code)) for p in db.scalars(stmt)]
# # # @router.get('/audit-logs')
# # # def audit_logs(action:str|None=None,from_:str|None=Query(None,alias='from'),to_:str|None=Query(None,alias='to'),limit:int=Query(200,ge=1,le=1000),user:User=Depends(admin),db:Session=Depends(get_db)):
# # #     from .models import AuditLog
# # #     stmt=select(AuditLog).order_by(AuditLog.created_at.desc()).limit(limit)
# # #     if action:stmt=stmt.where(AuditLog.action==action)
# # #     if from_:stmt=stmt.where(AuditLog.created_at>=datetime.fromisoformat(from_.replace('Z','+00:00')))
# # #     if to_:stmt=stmt.where(AuditLog.created_at<=datetime.fromisoformat(to_.replace('Z','+00:00')))
# # #     return [{"id":str(x.id),"createdAt":iso(x.created_at),"userLabel":x.user_label,"action":x.action,"targetId":x.target_id,"summary":x.summary} for x in db.scalars(stmt)]



# # # # from datetime import datetime, date, time, timedelta, timezone
# # # # from zoneinfo import ZoneInfo
# # # # from math import radians,sin,cos,asin,sqrt
# # # # from uuid import UUID
# # # # from fastapi import APIRouter, Depends, Query
# # # # from fastapi.responses import Response
# # # # from pydantic import BaseModel, Field
# # # # from sqlalchemy import select, func, and_
# # # # from sqlalchemy.orm import Session, selectinload
# # # # from .core import get_db, current_user, admin, employee, fail, employee_payload, iso, audit, hash_password, settings
# # # # from .models import User, Employee, Workplace, EmployeeWorkplace, Attendance, AttendanceStatus, PunchSource, SalaryRecord, Payment, AppSettings, Role, utcnow
# # # # router=APIRouter(tags=["application"])
# # # # TZ=ZoneInfo(settings.timezone_name)
# # # # class EmployeeCreate(BaseModel): employeeCode:str; firstName:str; lastName:str; email:str|None=None; phone:str|None=None; position:str|None=""; hireDate:date|None=None; address:str|None=None; baseDailySalary:int=Field(ge=0); departmentIds:list[str]=Field(min_length=1); password:str=Field(min_length=6)
# # # # class EmployeePatch(BaseModel): firstName:str|None=None; lastName:str|None=None; email:str|None=None; phone:str|None=None; position:str|None=None; hireDate:date|None=None; address:str|None=None; baseDailySalary:int|None=Field(default=None,ge=0); departmentIds:list[str]|None=None
# # # # class ActiveIn(BaseModel): active:bool
# # # # class PasswordUpdate(BaseModel): newPassword:str=Field(min_length=6)
# # # # class WorkplaceIn(BaseModel): name:str; latitude:float=Field(ge=-90,le=90); longitude:float=Field(ge=-180,le=180); radiusMeters:int=Field(default=100,ge=1,le=100000); geofencingEnabled:bool=True
# # # # class WorkplacePatch(BaseModel): name:str|None=None; latitude:float|None=Field(default=None,ge=-90,le=90); longitude:float|None=Field(default=None,ge=-180,le=180); radiusMeters:int|None=Field(default=None,ge=1,le=100000); geofencingEnabled:bool|None=None
# # # # class Location(BaseModel): latitude:float=Field(ge=-90,le=90); longitude:float=Field(ge=-180,le=180); altitude:float|None=None; accuracy:float=Field(default=0,ge=0); address:str|None=None
# # # # class ClockIn(BaseModel): workplaceId:UUID; location:Location
# # # # class ClockOut(BaseModel): location:Location
# # # # class AdminClockIn(BaseModel): employeeCode:str=Field(min_length=1,max_length=30); workplaceId:UUID
# # # # class AdminClockOut(BaseModel): exitTime:datetime|None=None
# # # # class PaymentIn(BaseModel): employeeCode:str; amount:int=Field(gt=0); note:str|None=None
# # # # class SettingsIn(BaseModel): dailySalary:int|None=Field(default=None,ge=0); normalWorkMinutes:int|None=Field(default=None,gt=0,le=1440); toleranceMinutes:int|None=Field(default=None,ge=0); normalEntryTime:str|None=None; presenceCheckEnabled:bool|None=None; presenceCheckIntervalMinutes:int|None=Field(default=None,ge=15,le=720); companyName:str|None=None; companyAddress:str|None=None; companyPhone:str|None=None; companyEmail:str|None=None; companyNif:str|None=None; companyStat:str|None=None; defaultTaxRate:float|None=Field(default=None,ge=0,le=100); documentFooter:str|None=None

# # # # def workplace_out(w): return {"id":str(w.id),"name":w.name,"latitude":float(w.latitude),"longitude":float(w.longitude),"radiusMeters":w.radius_meters,"geofencingEnabled":w.geofencing_enabled}
# # # # def haversine(lat1,lon1,lat2,lon2):
# # # #     r=6371000; a=radians(lat2-lat1); b=radians(lon2-lon1); h=sin(a/2)**2+cos(radians(lat1))*cos(radians(lat2))*sin(b/2)**2
# # # #     return 2*r*asin(sqrt(h))
# # # # def day_bounds(now=None):
# # # #     here=(now or utcnow()).astimezone(TZ); start=datetime.combine(here.date(),time.min,TZ).astimezone(timezone.utc); return here.date(),start,start+timedelta(days=1)
# # # # def gps(w,loc):
# # # #     distance=round(haversine(float(w.latitude),float(w.longitude),loc.latitude,loc.longitude),1); within=distance<=w.radius_meters
# # # #     return {"employeeLatitude":loc.latitude,"employeeLongitude":loc.longitude,"departmentLatitude":float(w.latitude),"departmentLongitude":float(w.longitude),"withinRadius":within,"distance":distance,"radiusMeters":w.radius_meters}
# # # # def att_out(a,db,with_names=False):
# # # #     emp=db.get(Employee,a.employee_code); w=db.get(Workplace,a.workplace_id) if a.workplace_id else None
# # # #     from .store import rows
# # # #     site=next((x for x in rows(db,"sites") if x.get("id")==str(a.site_id)),None) if a.site_id else None
# # # #     result={"id":str(a.id),"employeeCode":a.employee_code,"workDate":a.entry_time.astimezone(TZ).date().isoformat(),"workplaceId":str(a.workplace_id) if a.workplace_id else None,"departmentName":a.department_name,"siteId":str(a.site_id) if a.site_id else None,"status":a.status.value,"entryTime":iso(a.entry_time),"exitTime":iso(a.exit_time),"workedMinutes":a.worked_minutes,"dailySalary":a.daily_salary,"entrySource":a.entry_source.value,"exitSource":a.exit_source.value if a.exit_source else None,"entryLocation":a.entry_location,"exitLocation":a.exit_location,"entryGpsCheck":a.entry_gps_check,"exitGpsCheck":a.exit_gps_check}
# # # #     if with_names: result.update(employeeName=f"{emp.first_name} {emp.last_name}" if emp else "",siteName=site.get("name") if site else None)
# # # #     return result
# # # # def balance(db,code):
# # # #     earned=db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==code)) or 0
# # # #     paid=db.scalar(select(func.coalesce(func.sum(Payment.amount),0)).where(Payment.employee_code==code)) or 0
# # # #     return {"earned":int(earned),"paid":int(paid),"due":int(earned-paid)}
# # # # def ensure_employee_access(user,code):
# # # #     if user.role==Role.employee and user.employee_code!=code: fail(403,"FORBIDDEN","Accès réservé à vos données.")

# # # # def parse_uuid(value,label="identifiant"):
# # # #     try:return UUID(str(value))
# # # #     except (ValueError,TypeError,AttributeError):fail(400,"VALIDATION_ERROR",f"Le {label} est invalide.")

# # # # def check_workplace(db,code,wid):
# # # #     try: parsed=UUID(str(wid))
# # # #     except (ValueError,TypeError,AttributeError): fail(400,"VALIDATION_ERROR","Identifiant du lieu invalide.")
# # # #     w=db.get(Workplace,parsed)
# # # #     if not w: fail(404,"NOT_FOUND","Lieu de travail introuvable.")
# # # #     if not db.get(Employee,code) or not any(str(x.id)==str(w.id) for x in db.get(Employee,code).workplaces): fail(422,"DEPARTMENT_NOT_ALLOWED","Vous n'êtes pas autorisé à pointer sur ce lieu.")
# # # #     return w

# # # # def calculate_daily_salary(db,code,work_date,minutes):
# # # #     e=db.get(Employee,code); st=work_date
# # # #     prev=db.scalars(select(SalaryRecord.minutes).where(SalaryRecord.employee_code==code,SalaryRecord.date==st)).all(); all_minutes=sum(prev)+minutes
# # # #     cfg=db.get(AppSettings,1); normal=cfg.normal_work_minutes if cfg else 480
# # # #     from math import floor
# # # #     total=floor(e.base_daily_salary*min(all_minutes,normal)/normal+0.5) if normal else 0
# # # #     previously=sum(db.scalars(select(SalaryRecord.amount).where(SalaryRecord.employee_code==code,SalaryRecord.date==st)).all())
# # # #     return max(0,total-previously)

# # # # @router.get('/employees')
# # # # def employees(active:bool|None=None,q:str|None=None,departmentId:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
# # # #     stmt=select(Employee).options(selectinload(Employee.workplaces)).order_by(Employee.last_name,Employee.first_name)
# # # #     if active is not None: stmt=stmt.where(Employee.active==active)
# # # #     if q: stmt=stmt.where((Employee.first_name.ilike(f"%{q}%"))|(Employee.last_name.ilike(f"%{q}%"))|(Employee.employee_code.ilike(f"%{q}%")))
# # # #     if departmentId: stmt=stmt.join(Employee.workplaces).where(Workplace.id==parse_uuid(departmentId,"lieu de travail"))
# # # #     return [employee_payload(e,db) for e in db.scalars(stmt).unique()]
# # # # @router.get('/employees/{code}')
# # # # def get_employee(code:str,user:User=Depends(current_user),db:Session=Depends(get_db)):
# # # #     ensure_employee_access(user,code); e=db.scalar(select(Employee).options(selectinload(Employee.workplaces)).where(Employee.employee_code==code))
# # # #     if not e: fail(404,"NOT_FOUND","Salarié introuvable.")
# # # #     return employee_payload(e,db)
# # # # @router.get('/me/employee')
# # # # def my_employee(user:User=Depends(employee),db:Session=Depends(get_db)): return get_employee(user.employee_code,user,db)
# # # # @router.post('/employees',status_code=201)
# # # # def create_employee(data:EmployeeCreate,user:User=Depends(admin),db:Session=Depends(get_db)):
# # # #     code=data.employeeCode.strip()
# # # #     if not code or len(code)>30: fail(400,"VALIDATION_ERROR","L'identifiant salarié est obligatoire et limité à 30 caractères.")
# # # #     if not data.firstName.strip() or not data.lastName.strip(): fail(400,"VALIDATION_ERROR","Le prénom et le nom sont obligatoires.")
# # # #     if db.scalar(select(Employee.employee_code).where(func.lower(Employee.employee_code)==code.lower())): fail(409,"EMPLOYEE_CODE_TAKEN","Cet identifiant est déjà utilisé par un autre salarié.")
# # # #     ws=[]
# # # #     for wid in data.departmentIds:
# # # #         w=db.get(Workplace,parse_uuid(wid,"lieu de travail"))
# # # #         if not w: fail(400,"VALIDATION_ERROR","Un lieu de travail est invalide.")
# # # #         ws.append(w)
# # # #     email=data.email.strip().lower() if data.email and data.email.strip() else None
# # # #     if email and db.scalar(select(User.id).where(func.lower(User.email)==email)): fail(409,"EMAIL_TAKEN","Cette adresse e-mail est déjà utilisée.")
# # # #     e=Employee(employee_code=code,first_name=data.firstName.strip(),last_name=data.lastName.strip(),email=email,phone=data.phone,position=data.position or "",hire_date=data.hireDate,address=data.address,base_daily_salary=data.baseDailySalary,workplaces=ws)
# # # #     db.add(e); db.flush(); db.add(User(role=Role.employee,employee_code=code,email=email,password_hash=hash_password(data.password))); audit(db,user,"EMPLOYEE_CREATED",code,f"Salarié {e.first_name} {e.last_name} ({code}) créé"); db.commit(); return employee_payload(e,db)
# # # # @router.patch('/employees/{code}')
# # # # def patch_employee(code:str,data:EmployeePatch,user:User=Depends(admin),db:Session=Depends(get_db)):
# # # #     from .store import lock_domain
# # # #     lock_domain(db,"employees",code)
# # # #     e=db.get(Employee,code)
# # # #     if not e: fail(404,"NOT_FOUND","Salarié introuvable.")
# # # #     account=db.scalar(select(User).where(User.employee_code==code))
# # # #     fields=data.model_fields_set
# # # #     for field,key in [("firstName","first_name"),("lastName","last_name"),("email","email"),("phone","phone"),("position","position"),("hireDate","hire_date"),("address","address"),("baseDailySalary","base_daily_salary")]:
# # # #         if field in fields:
# # # #             v=getattr(data,field)
# # # #             if field in ("firstName","lastName") and (v is None or not v.strip()): fail(400,"VALIDATION_ERROR","Le prénom et le nom ne peuvent pas être vides.")
# # # #             if field=="baseDailySalary" and v is None: fail(400,"VALIDATION_ERROR","Le salaire journalier ne peut pas être nul.")
# # # #             if field=="email":
# # # #                 email=v.strip().lower() if v and v.strip() else None
# # # #                 if email and db.scalar(select(User.id).where(func.lower(User.email)==email,User.id!=account.id if account else True)): fail(409,"EMAIL_TAKEN","Cette adresse e-mail est déjà utilisée.")
# # # #                 e.email=email
# # # #                 if account: account.email=email
# # # #             else: setattr(e,key,v.strip() if field in ("firstName","lastName") else (v or "" if field=="position" else v))
# # # #     if "departmentIds" in fields:
# # # #         if data.departmentIds is None: fail(400,"VALIDATION_ERROR","Au moins un lieu de travail est requis.")
# # # #         if not data.departmentIds: fail(400,"VALIDATION_ERROR","Au moins un lieu de travail est requis.")
# # # #         selected=[db.get(Workplace,parse_uuid(i,"lieu de travail")) for i in data.departmentIds]
# # # #         if any(w is None for w in selected): fail(400,"VALIDATION_ERROR","Un lieu de travail est invalide.")
# # # #         e.workplaces=selected
# # # #     audit(db,user,"EMPLOYEE_UPDATED",code,"Fiche salarié modifiée");db.commit();return employee_payload(e,db)
# # # # @router.patch('/employees/{code}/active',status_code=204)
# # # # def active_employee(code:str,data:ActiveIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# # # #     from .store import lock_domain
# # # #     lock_domain(db,"employees",code)
# # # #     e=db.get(Employee,code); u=db.scalar(select(User).where(User.employee_code==code))
# # # #     if not e or not u:fail(404,"NOT_FOUND","Salarié introuvable.")
# # # #     e.active=data.active;u.active=data.active;u.token_version+=1
# # # #     if not data.active: db.execute(__import__('sqlalchemy').update(__import__('app.models',fromlist=['RefreshToken']).RefreshToken).where(__import__('app.models',fromlist=['RefreshToken']).RefreshToken.user_id==u.id).values(revoked_at=utcnow()))
# # # #     audit(db,user,"EMPLOYEE_ENABLED" if data.active else "EMPLOYEE_DISABLED",code,"Statut du salarié modifié");uid=str(u.id);db.commit()
# # # #     if not data.active:
# # # #         from .store import emit_after_commit
# # # #         emit_after_commit(db,{"type":"session.revoked"},{uid})
# # # # @router.put('/employees/{code}/password',status_code=204)
# # # # def employee_password(code:str,data:PasswordUpdate,user:User=Depends(admin),db:Session=Depends(get_db)):
# # # #     from .store import lock_domain
# # # #     lock_domain(db,"employees",code)
# # # #     u=db.scalar(select(User).where(User.employee_code==code))
# # # #     if not u:fail(404,"NOT_FOUND","Salarié introuvable.")
# # # #     u.password_hash=hash_password(data.newPassword);u.token_version+=1
# # # #     from .models import RefreshToken
# # # #     db.execute(__import__('sqlalchemy').update(RefreshToken).where(RefreshToken.user_id==u.id).values(revoked_at=utcnow()))
# # # #     audit(db,user,"EMPLOYEE_PASSWORD_CHANGED",code,"Mot de passe de salarié modifié");uid=str(u.id);db.commit()
# # # #     from .store import emit_after_commit
# # # #     emit_after_commit(db,{"type":"session.revoked"},{uid})
# # # # @router.delete('/employees/{code}',status_code=204)
# # # # def delete_employee(code:str,user:User=Depends(admin),db:Session=Depends(get_db)):
# # # #     from .store import lock_domain
# # # #     lock_domain(db,"employees",code)
# # # #     e=db.get(Employee,code)
# # # #     if not e:fail(404,"NOT_FOUND","Salarié introuvable.")
# # # #     if db.scalar(select(Attendance.id).where(Attendance.employee_code==code).limit(1)) or db.scalar(select(Payment.id).where(Payment.employee_code==code).limit(1)):fail(409,"HAS_HISTORY","Ce salarié possède un historique. Désactivez-le plutôt.")
# # # #     u=db.scalar(select(User).where(User.employee_code==code))
# # # #     if u:
# # # #         from .store import rows,save,remove
# # # #         uid=str(u.id)
# # # #         for chat in rows(db,"chats"):
# # # #             if chat.get("directUserId")==uid:
# # # #                 chat_id=str(chat.get("id"))
# # # #                 for m in rows(db,"messages"):
# # # #                     if m.get("chatId")==chat_id: remove(db,"messages",str(m.get("id")))
# # # #                 for r in rows(db,"reads"):
# # # #                     if r.get("chatId")==chat_id: remove(db,"reads",f"{chat_id}:{r.get('userId')}")
# # # #                 remove(db,"chats",chat_id)
# # # #             elif uid in chat.get("memberIds",[]):
# # # #                 chat["memberIds"]=[x for x in chat.get("memberIds",[]) if x!=uid];save(db,"chats",chat,str(chat["id"]))
# # # #         for domain in ("site_members","leaves","attendance_tracking"):
# # # #             for item in rows(db,domain):
# # # #                 if item.get("employeeCode")==code or (domain=="attendance_tracking" and item.get("employeeCode")==code):remove(db,domain,str(item.get("id") or item.get("attendanceId")))
# # # #     else: uid=None
# # # #     audit(db,user,"EMPLOYEE_DELETED",code,f"Salarié {e.first_name} {e.last_name} ({code}) supprimé");db.delete(e);db.commit()
# # # #     if uid:
# # # #         from .store import emit_after_commit
# # # #         emit_after_commit(db,{"type":"session.revoked"},{uid})
# # # # @router.get('/employees/{code}/balance')
# # # # def employee_balance(code:str,user:User=Depends(current_user),db:Session=Depends(get_db)):ensure_employee_access(user,code);return balance(db,code)
# # # # @router.get('/me/balance')
# # # # def my_balance(user:User=Depends(employee),db:Session=Depends(get_db)):return balance(db,user.employee_code)

# # # # @router.get('/workplaces')
# # # # def workplaces(user:User=Depends(current_user),db:Session=Depends(get_db)):return [workplace_out(w) for w in db.scalars(select(Workplace).order_by(Workplace.name))]
# # # # @router.post('/workplaces',status_code=201)
# # # # def create_workplace(data:WorkplaceIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# # # #     w=Workplace(name=data.name,latitude=data.latitude,longitude=data.longitude,radius_meters=data.radiusMeters,geofencing_enabled=data.geofencingEnabled);db.add(w);db.flush();audit(db,user,"WORKPLACE_CREATED",w.id,w.name);db.commit();return workplace_out(w)
# # # # @router.patch('/workplaces/{wid}')
# # # # def update_workplace(wid:str,data:WorkplacePatch,user:User=Depends(admin),db:Session=Depends(get_db)):
# # # #     from .store import lock_domain
# # # #     lock_domain(db,"workplaces",wid)
# # # #     w=db.get(Workplace,parse_uuid(wid,"lieu de travail"));
# # # #     if not w:fail(404,"NOT_FOUND","Lieu de travail introuvable.")
# # # #     for src,dst in [("name","name"),("latitude","latitude"),("longitude","longitude"),("radiusMeters","radius_meters"),("geofencingEnabled","geofencing_enabled")]:
# # # #         if src in data.model_fields_set:
# # # #             value=getattr(data,src)
# # # #             if value is None: fail(400,"VALIDATION_ERROR",f"Le champ {src} ne peut pas être nul.")
# # # #             if src=="name" and not value.strip(): fail(400,"VALIDATION_ERROR","Le nom du lieu est obligatoire.")
# # # #             setattr(w,dst,value.strip() if src=="name" else value)
# # # #     audit(db,user,"WORKPLACE_UPDATED",w.id,w.name);db.commit();return workplace_out(w)
# # # # @router.delete('/workplaces/{wid}',status_code=204)
# # # # def delete_workplace(wid:str,user:User=Depends(admin),db:Session=Depends(get_db)):
# # # #     from .store import lock_domain,rows,save
# # # #     lock_domain(db,"workplaces",wid)
# # # #     w=db.get(Workplace,parse_uuid(wid,"lieu de travail"));
# # # #     if not w:fail(404,"NOT_FOUND","Lieu de travail introuvable.")
# # # #     for site in rows(db,"sites"):
# # # #         if site.get("workplaceId")==str(w.id): site["workplaceId"]=None;save(db,"sites",site,str(site["id"]))
# # # #     audit(db,user,"WORKPLACE_DELETED",w.id,w.name);db.delete(w);db.commit()
# # # # @router.get('/settings')
# # # # def get_settings(user:User=Depends(current_user),db:Session=Depends(get_db)):
# # # #     s=db.get(AppSettings,1)
# # # #     if not s:return {"dailySalary":20000,"normalWorkMinutes":480,"toleranceMinutes":10,"normalEntryTime":"08:00","presenceCheckEnabled":True,"presenceCheckIntervalMinutes":60,"companyName":"","companyAddress":"","companyPhone":"","companyEmail":"","companyNif":"","companyStat":"","defaultTaxRate":0,"documentFooter":""}
# # # #     return settings_out(s)
# # # # def settings_out(s):return {"dailySalary":s.daily_salary,"normalWorkMinutes":s.normal_work_minutes,"toleranceMinutes":s.tolerance_minutes,"normalEntryTime":s.normal_entry_time,"presenceCheckEnabled":s.presence_check_enabled,"presenceCheckIntervalMinutes":s.presence_check_interval_minutes,"companyName":s.company_name or "","companyAddress":s.company_address or "","companyPhone":s.company_phone or "","companyEmail":s.company_email or "","companyNif":s.company_nif or "","companyStat":s.company_stat or "","defaultTaxRate":float(s.default_tax_rate or 0),"documentFooter":s.document_footer or ""}
# # # # @router.put('/settings')
# # # # def put_settings(data:SettingsIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# # # #     s=db.get(AppSettings,1) or AppSettings(id=1);db.add(s)
# # # #     for a,b in [("dailySalary","daily_salary"),("normalWorkMinutes","normal_work_minutes"),("toleranceMinutes","tolerance_minutes"),("normalEntryTime","normal_entry_time"),("presenceCheckEnabled","presence_check_enabled"),("presenceCheckIntervalMinutes","presence_check_interval_minutes"),("companyName","company_name"),("companyAddress","company_address"),("companyPhone","company_phone"),("companyEmail","company_email"),("companyNif","company_nif"),("companyStat","company_stat"),("defaultTaxRate","default_tax_rate"),("documentFooter","document_footer")]:
# # # #         if a in data.model_fields_set:
# # # #             value=getattr(data,a)
# # # #             if value is None and not (a.startswith("company") or a=="documentFooter"):
# # # #                 fail(400,"VALIDATION_ERROR",f"Le champ {a} ne peut pas être nul.")
# # # #             if a=="normalEntryTime" and value is not None:
# # # #                 try: datetime.strptime(value,"%H:%M")
# # # #                 except ValueError: fail(400,"VALIDATION_ERROR","Heure d'entrée invalide (HH:mm).")
# # # #             if a.startswith("company") or a=="documentFooter": value=value or ""
# # # #             setattr(s,b,value)
# # # #     audit(db,user,"SETTINGS_UPDATED",1,"Paramètres modifiés");db.commit();return settings_out(s)

# # # # @router.post('/attendance/clock-in')
# # # # def clock_in(data:ClockIn,user:User=Depends(employee),db:Session=Depends(get_db)):
# # # #     code=user.employee_code
# # # #     from .store import lock_domain
# # # #     lock_domain(db,"attendance",code)
# # # #     if db.scalar(select(Attendance.id).where(Attendance.employee_code==code,Attendance.status==AttendanceStatus.EN_COURS)):fail(409,"ALREADY_CLOCKED_IN","Vous avez déjà un pointage en cours.")
# # # #     w=check_workplace(db,code,data.workplaceId);check=gps(w,data.location)
# # # #     if w.geofencing_enabled and not check['withinRadius']:fail(422,"GPS_OUT_OF_RANGE","Pointage refusé — vous êtes en dehors du rayon autorisé.",{"distance":check['distance'],"radiusMeters":w.radius_meters})
# # # #     at=Attendance(employee_code=code,workplace_id=w.id,department_name=w.name,status=AttendanceStatus.EN_COURS,entry_time=utcnow(),entry_source=PunchSource.EMPLOYEE,entry_location=data.location.model_dump(),entry_gps_check=check)
# # # #     from .sites_api import _effective_site_id
# # # #     site_id=_effective_site_id(db,w.id,at.entry_time,None)
# # # #     if site_id:
# # # #         try: at.site_id=UUID(site_id)
# # # #         except (ValueError,TypeError): pass
# # # #     db.add(at);db.commit();db.refresh(at)
# # # #     from .store import emit_after_commit
# # # #     emit_after_commit(db,{"type":"attendance.updated"})
# # # #     return {"attendance":att_out(at,db),"gpsCheck":check}
# # # # @router.post('/attendance/clock-out')
# # # # def clock_out(data:ClockOut,user:User=Depends(employee),db:Session=Depends(get_db)):
# # # #     from .store import lock_domain
# # # #     lock_domain(db,"attendance",user.employee_code)
# # # #     at=db.scalar(select(Attendance).where(Attendance.employee_code==user.employee_code,Attendance.status==AttendanceStatus.EN_COURS).with_for_update())
# # # #     if not at:fail(409,"NO_OPEN_SESSION","Aucun pointage en cours.")
# # # #     w=db.get(Workplace,at.workplace_id) if at.workplace_id else None; check=gps(w,data.location) if w else {"withinRadius":True,"distance":0,"radiusMeters":0,"location":data.location.model_dump()}
# # # #     if w and w.geofencing_enabled and not check['withinRadius']:fail(422,"GPS_OUT_OF_RANGE","Pointage refusé — vous êtes en dehors du rayon autorisé.",{"distance":check['distance'],"radiusMeters":w.radius_meters})
# # # #     now=utcnow();mins=max(0,round((now-at.entry_time).total_seconds()/60));workday=at.entry_time.astimezone(TZ).date();amount=calculate_daily_salary(db,user.employee_code,workday,mins)
# # # #     at.exit_time=now;at.status=AttendanceStatus.TERMINEE;at.worked_minutes=mins;at.daily_salary=amount;at.exit_source=PunchSource.EMPLOYEE;at.exit_location=data.location.model_dump();at.exit_gps_check=check
# # # #     prev=int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==user.employee_code)) or 0);db.add(SalaryRecord(attendance_id=at.id,employee_code=user.employee_code,date=workday,minutes=mins,amount=amount,cumulative_salary=prev+amount))
# # # #     from .store import emit_after_commit, remove
# # # #     remove(db,"attendance_tracking",str(at.id))
# # # #     db.commit()
# # # #     emit_after_commit(db,{"type":"attendance.updated"})
# # # #     return {"workedMinutes":mins,"dailySalary":amount,"gpsCheck":check}
# # # # @router.get('/me/attendance/today')
# # # # def today_att(user:User=Depends(employee),db:Session=Depends(get_db)):
# # # #     d,start,end=day_bounds(); rows=db.scalars(select(Attendance).where(Attendance.employee_code==user.employee_code,Attendance.entry_time>=start,Attendance.entry_time<end).order_by(Attendance.entry_time)).all();return [att_out(a,db) for a in rows]
# # # # @router.get('/me/attendance')
# # # # def my_att(limit:int=Query(60,ge=1,le=300),user:User=Depends(employee),db:Session=Depends(get_db)):
# # # #     rows=db.scalars(select(Attendance).where(Attendance.employee_code==user.employee_code).order_by(Attendance.entry_time.desc()).limit(limit)).all();return [att_out(a,db) for a in rows]
# # # # @router.get('/attendance')
# # # # def list_att(date_:str|None=Query(None,alias='date'),from_:str|None=Query(None,alias='from'),to_:str|None=Query(None,alias='to'),employeeCode:str|None=None,siteId:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
# # # #     stmt=select(Attendance).order_by(Attendance.entry_time.desc())
# # # #     def valid_day(v,label):
# # # #         try:return date.fromisoformat(v)
# # # #         except (ValueError,TypeError):fail(400,"VALIDATION_ERROR",f"La date {label} est invalide.")
# # # #     if date_:
# # # #         target=valid_day(date_,"date"); ds=datetime.combine(target,time.min,TZ).astimezone(timezone.utc); de=ds+timedelta(days=1);stmt=stmt.where(Attendance.entry_time>=ds,Attendance.entry_time<de)
# # # #     if from_:
# # # #         target=valid_day(from_,"from"); ds=datetime.combine(target,time.min,TZ).astimezone(timezone.utc);stmt=stmt.where(Attendance.entry_time>=ds)
# # # #     if to_:
# # # #         target=valid_day(to_,"to"); de=datetime.combine(target+timedelta(days=1),time.min,TZ).astimezone(timezone.utc);stmt=stmt.where(Attendance.entry_time<de)
# # # #     if employeeCode:stmt=stmt.where(Attendance.employee_code==employeeCode)
# # # #     if siteId:
# # # #         try: site_uuid=UUID(siteId)
# # # #         except (ValueError,TypeError):fail(400,"VALIDATION_ERROR","Identifiant chantier invalide.")
# # # #         stmt=stmt.where(Attendance.site_id==site_uuid)
# # # #     return [att_out(a,db,True) for a in db.scalars(stmt.order_by(None).order_by(Attendance.entry_time.asc()))]
# # # # @router.post('/admin/attendance/clock-in')
# # # # def admin_clock_in(data:AdminClockIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# # # #     code=data.employeeCode.strip(); emp=db.get(Employee,code)
# # # #     if not emp:fail(404,"NOT_FOUND","Salarié introuvable.")
# # # #     if not emp.active:fail(422,"ACCOUNT_DISABLED","Ce salarié est désactivé.")
# # # #     from .store import lock_domain
# # # #     lock_domain(db,"attendance",code)
# # # #     w=db.get(Workplace,data.workplaceId)
# # # #     if not w:fail(404,"NOT_FOUND","Lieu de travail introuvable.")
# # # #     if db.scalar(select(Attendance.id).where(Attendance.employee_code==code,Attendance.status==AttendanceStatus.EN_COURS)):fail(409,"ALREADY_CLOCKED_IN","Ce salarié a déjà un pointage en cours.")
# # # #     a=Attendance(employee_code=code,workplace_id=w.id,department_name=w.name,entry_time=utcnow(),entry_source=PunchSource.ADMIN)
# # # #     from .store import emit_after_commit
# # # #     from .sites_api import _effective_site_id
# # # #     site_id=_effective_site_id(db,w.id,a.entry_time,None)
# # # #     if site_id:
# # # #         try:a.site_id=UUID(site_id)
# # # #         except (ValueError,TypeError):pass
# # # #     db.add(a);db.flush();audit(db,user,"ATTENDANCE_CREATED",a.id,f"Pointage démarré à distance pour {emp.first_name} {emp.last_name} ({w.name})");attendance_id=str(a.id);db.commit();emit_after_commit(db,{"type":"attendance.updated"});return {"id":attendance_id}
# # # # @router.post('/admin/attendance/{aid}/clock-out')
# # # # def admin_clock_out(aid:UUID,data:AdminClockOut,user:User=Depends(admin),db:Session=Depends(get_db)):
# # # #     a=db.get(Attendance,aid);
# # # #     if not a:fail(404,"NOT_FOUND","Pointage introuvable.")
# # # #     from .store import lock_domain
# # # #     lock_domain(db,"attendance",a.employee_code)
# # # #     a=db.scalar(select(Attendance).where(Attendance.id==aid).with_for_update())
# # # #     if a.status!=AttendanceStatus.EN_COURS:fail(409,"ALREADY_FINISHED","Ce pointage est déjà terminé.")
# # # #     exit_time=data.exitTime or utcnow()
# # # #     if exit_time.tzinfo is None: exit_time=exit_time.replace(tzinfo=TZ)
# # # #     if exit_time<a.entry_time or exit_time>utcnow():fail(400,"VALIDATION_ERROR","Heure de sortie invalide.")
# # # #     mins=max(0,round((exit_time-a.entry_time).total_seconds()/60));d=a.entry_time.astimezone(TZ).date();amount=calculate_daily_salary(db,a.employee_code,d,mins);a.exit_time=exit_time;a.status=AttendanceStatus.TERMINEE;a.worked_minutes=mins;a.daily_salary=amount;a.exit_source=PunchSource.ADMIN
# # # #     prev=int(db.scalar(select(func.coalesce(func.sum(SalaryRecord.amount),0)).where(SalaryRecord.employee_code==a.employee_code)) or 0);db.add(SalaryRecord(attendance_id=a.id,employee_code=a.employee_code,date=d,minutes=mins,amount=amount,cumulative_salary=prev+amount));audit(db,user,"ATTENDANCE_UPDATED",a.id,"Pointage arrêté à distance")
# # # #     from .store import emit_after_commit, remove
# # # #     remove(db,"attendance_tracking",str(a.id))
# # # #     db.commit()
# # # #     emit_after_commit(db,{"type":"attendance.updated"})
# # # #     return {"workedMinutes":mins,"dailySalary":amount}
# # # # @router.get('/me/salary')
# # # # def my_salary(user:User=Depends(employee),db:Session=Depends(get_db)):
# # # #     rows=db.scalars(select(SalaryRecord).where(SalaryRecord.employee_code==user.employee_code).order_by(SalaryRecord.created_at.desc())).all();bal=balance(db,user.employee_code);return {"records":[{"id":str(r.id),"employeeCode":r.employee_code,"attendanceId":str(r.attendance_id),"workDate":r.date.isoformat(),"workedMinutes":r.minutes,"dailySalary":r.amount,"cumulativeSalary":r.cumulative_salary,"createdAt":iso(r.created_at)} for r in rows],**bal,"totalMinutes":sum(r.minutes for r in rows)}
# # # # @router.get('/salary/summary')
# # # # def salary_summary(user:User=Depends(admin),db:Session=Depends(get_db)):
# # # #     result=[]; totals={"earned":0,"paid":0,"due":0}
# # # #     for e in db.scalars(select(Employee).order_by(Employee.last_name,Employee.first_name)):
# # # #         b=balance(db,e.employee_code);result.append({"employee":employee_payload(e,db),**b});
# # # #         for k in totals:totals[k]+=b[k]
# # # #     return {"rows":result,"totals":totals}
# # # # @router.post('/payments',status_code=201)
# # # # def create_payment(data:PaymentIn,user:User=Depends(admin),db:Session=Depends(get_db)):
# # # #     from .store import lock_domain
# # # #     lock_domain(db,"salary",data.employeeCode)
# # # #     e=db.get(Employee,data.employeeCode)
# # # #     if not e:fail(404,"NOT_FOUND","Salarié introuvable.")
# # # #     db.scalar(select(Employee.employee_code).where(Employee.employee_code==data.employeeCode).with_for_update())
# # # #     b=balance(db,data.employeeCode)
# # # #     if data.amount>b['due']:fail(422,"AMOUNT_EXCEEDS_DUE","Le montant dépasse le reste à payer.",{"due":b['due']})
# # # #     p=Payment(employee_code=data.employeeCode,amount=data.amount,note=data.note,created_by=user.id);db.add(p);audit(db,user,"PAYMENT_CREATED",data.employeeCode,f"Paiement {data.amount} Ar");db.commit();db.refresh(p);return payment_out(p,e)
# # # # def payment_out(p,e):return {"id":str(p.id),"employeeCode":p.employee_code,"employeeName":f"{e.first_name} {e.last_name}" if e else p.employee_code,"amount":p.amount,"note":p.note or "","date":p.created_at.astimezone(TZ).date().isoformat(),"createdAt":iso(p.created_at)}
# # # # @router.get('/payments')
# # # # def payments(employeeCode:str|None=None,user:User=Depends(admin),db:Session=Depends(get_db)):
# # # #     code=employeeCode
# # # #     stmt=select(Payment).order_by(Payment.created_at.desc())
# # # #     if code:stmt=stmt.where(Payment.employee_code==code)
# # # #     return [payment_out(p,db.get(Employee,p.employee_code)) for p in db.scalars(stmt)]
# # # # @router.get('/me/payments')
# # # # def my_payments(user:User=Depends(employee),db:Session=Depends(get_db)):
# # # #     stmt=select(Payment).where(Payment.employee_code==user.employee_code).order_by(Payment.created_at.desc())
# # # #     return [payment_out(p,db.get(Employee,p.employee_code)) for p in db.scalars(stmt)]
# # # # @router.get('/audit-logs')
# # # # def audit_logs(action:str|None=None,from_:str|None=Query(None,alias='from'),to_:str|None=Query(None,alias='to'),limit:int=Query(200,ge=1,le=1000),user:User=Depends(admin),db:Session=Depends(get_db)):
# # # #     from .models import AuditLog
# # # #     stmt=select(AuditLog).order_by(AuditLog.created_at.desc()).limit(limit)
# # # #     if action:stmt=stmt.where(AuditLog.action==action)
# # # #     if from_:stmt=stmt.where(AuditLog.created_at>=datetime.fromisoformat(from_.replace('Z','+00:00')))
# # # #     if to_:stmt=stmt.where(AuditLog.created_at<=datetime.fromisoformat(to_.replace('Z','+00:00')))
# # # #     return [{"id":str(x.id),"createdAt":iso(x.created_at),"userLabel":x.user_label,"action":x.action,"targetId":x.target_id,"summary":x.summary} for x in db.scalars(stmt)]
