import csv, random, uuid, math, os, json, zipfile
from datetime import datetime, timedelta, date
from collections import defaultdict

SEED=20260718
random.seed(SEED)
OUT='/mnt/data/EDNS_Hospital_Synthetic_Data'
os.makedirs(OUT, exist_ok=True)
START=datetime(2025,7,1)
END=datetime(2026,6,30,23,59,59)


def rid(prefix, n): return f'{prefix}{n:07d}'
def dtstr(x): return x.strftime('%Y-%m-%d %H:%M:%S') if isinstance(x, datetime) else x.isoformat()
def write_csv(name, headers, rows):
    path=os.path.join(OUT,name+'.csv')
    with open(path,'w',newline='',encoding='utf-8') as f:
        w=csv.writer(f); w.writerow(headers); w.writerows(rows)
    return path

def rand_dt(start=START,end=END):
    return start+timedelta(seconds=random.randint(0,int((end-start).total_seconds())))

def weighted(items, weights): return random.choices(items, weights=weights,k=1)[0]

# --- Master data ---
hospital=[['H001','EDNS CityCare Hospital','300-bed multi-specialty tertiary hospital','Asia/Kolkata']]
facilities=[['F001','H001','Main Hospital'],['F002','H001','Daycare & Diagnostics Centre']]
dep_names=['Emergency','General Medicine','Cardiology','Neurology','Orthopaedics','General Surgery','Obstetrics & Gynaecology','Paediatrics','Oncology','Nephrology','Urology','ENT','Ophthalmology','Dermatology','Pulmonology','Gastroenterology','ICU','Operating Theatre','Laboratory','Radiology','Pharmacy','Revenue Cycle']
departments=[]
for i,n in enumerate(dep_names,1): departments.append([f'D{i:03d}','H001','F001' if i<19 or i>21 else 'F002',n,'Clinical Operations' if i<=18 else 'Support Operations'])
specialties=[('S001','General Medicine','D002'),('S002','Cardiology','D003'),('S003','Neurology','D004'),('S004','Orthopaedics','D005'),('S005','General Surgery','D006'),('S006','Obstetrics & Gynaecology','D007'),('S007','Paediatrics','D008'),('S008','Oncology','D009'),('S009','Nephrology','D010'),('S010','Urology','D011'),('S011','ENT','D012'),('S012','Ophthalmology','D013'),('S013','Dermatology','D014'),('S014','Pulmonology','D015'),('S015','Gastroenterology','D016'),('S016','Emergency Medicine','D001')]
first_names=['Aarav','Vihaan','Aditya','Arjun','Sai','Reyansh','Ishaan','Ananya','Diya','Aadhya','Meera','Kavya','Riya','Nisha','Rahul','Vikram','Neha','Pooja','Kiran','Sanjay']
last_names=['Sharma','Reddy','Patel','Nair','Iyer','Singh','Gupta','Kumar','Das','Joshi','Mehta','Rao','Verma','Bose','Menon']
doctors=[]
for i in range(1,76):
    sp=specialties[(i-1)%len(specialties)]
    doctors.append([rid('DOC',i),f'Dr. {random.choice(first_names)} {random.choice(last_names)}',sp[0],sp[2],weighted(['Consultant','Senior Consultant','Visiting Consultant'],[55,30,15]),round(random.uniform(0.65,1.0),2),'Active'])
roles=['Nurse','Technician','Receptionist','Billing Executive','Porter','Housekeeping','Maintenance','Insurance Executive','Pharmacist','Lab Technician']
staff=[]
for i in range(1,651):
    role=weighted(roles,[35,10,8,8,8,8,5,5,7,6]); dept=random.choice(departments)[0]
    staff.append([rid('STF',i),f'{random.choice(first_names)} {random.choice(last_names)}',role,dept,weighted(['Day','Evening','Night'],[50,30,20]),'Active'])
payers=[['PAY001','Self Pay','Cash',''],['PAY002','Aarogya Insurance','Insurance','TPA01'],['PAY003','National Health Assurance','Insurance','TPA02'],['PAY004','SecureLife Health','Insurance','TPA03'],['PAY005','PrimeCare Insurance','Insurance','TPA01'],['PAY006','Government Scheme','Government','TPA04']]
for i in range(7,16): payers.append([f'PAY{i:03d}',f'Corporate {i-6}','Corporate',''])
corporates=[[f'COR{i:03d}',f'Corporate Client {i}',f'PAY{6+i:03d}',random.choice(['IT','Manufacturing','Banking','Education'])] for i in range(1,10)]

# beds 300
beds=[]
wards=['Ward A','Ward B','Ward C','Ward D','Ward E','ICU','HDU','Maternity','Paediatric Ward','Oncology Ward']
for i in range(1,301):
    ward=wards[(i-1)%len(wards)]
    bed_type='ICU' if ward=='ICU' else ('HDU' if ward=='HDU' else 'General')
    beds.append([rid('BED',i),'F001',ward,f'R{math.ceil(i/3):03d}',bed_type,1])

patients=[]
for i in range(1,20001):
    dob=date(random.randint(1940,2022),random.randint(1,12),random.randint(1,28))
    gender=weighted(['M','F','Other'],[49,50,1]); payer=weighted([p[0] for p in payers],[28,13,12,10,8,7,4,4,3,3,2,2,1,1,1])
    patients.append([rid('PAT',i),f'{random.choice(first_names)} {random.choice(last_names)}',dob.isoformat(),gender,payer,random.choice(['Hyderabad','Secunderabad','Warangal','Karimnagar','Nizamabad']),random.choice(['A+','A-','B+','B-','O+','O-','AB+','AB-'])])

# Doctor sessions and slots
sessions=[]; slots=[]; slot_id=1
for day_offset in range((END.date()-START.date()).days+1):
    d=START.date()+timedelta(days=day_offset)
    for doc in doctors:
        if random.random() < (0.72 if d.weekday()<6 else 0.35):
            start_hour=weighted([8,9,10,14,15,16],[12,18,10,18,12,8]); dur=random.choice([180,240])
            ps=datetime.combine(d,datetime.min.time())+timedelta(hours=start_hour)
            delay=max(0,int(random.gauss(8,12)))
            actual=ps+timedelta(minutes=delay)
            sid=rid('SES',len(sessions)+1)
            sessions.append([sid,doc[0],doc[3],'LOC-OPD',dtstr(ps),dtstr(ps+timedelta(minutes=dur)),dtstr(actual),dtstr(actual+timedelta(minutes=dur)), 'Completed'])
            for m in range(0,dur,20):
                st=ps+timedelta(minutes=m)
                slots.append([rid('SLT',slot_id),sid,doc[0],dtstr(st),dtstr(st+timedelta(minutes=20)),1,'Available','OPD']); slot_id+=1

# Appointments
appointments=[]; encounter_rows=[]; encounter_events=[]
booked_slot_ids=[]
slot_lookup={r[0]:r for r in slots}
patient_ids=[p[0] for p in patients]
channels=['Call Centre','Web','App','Walk-in','Referral','Corporate']
app_status_weights=[72,10,8,7,3]
selected_slots=random.sample(slots, min(45000,len(slots)))
for i,s in enumerate(selected_slots,1):
    sched=datetime.strptime(s[3],'%Y-%m-%d %H:%M:%S')
    booked=sched-timedelta(days=max(0,int(random.expovariate(1/7))))-timedelta(minutes=random.randint(0,600))
    status=weighted(['Attended','No-show','Cancelled','Rescheduled','Pending'],app_status_weights)
    patient=random.choice(patient_ids); channel=weighted(channels,[18,22,25,12,13,10])
    cancel_reason='' if status not in ('Cancelled','Rescheduled') else weighted(['Patient request','Doctor unavailable','Financial issue','Transport issue','Duplicate booking'],[40,22,15,10,13])
    aid=rid('APT',i)
    appointments.append([aid,s[0],patient,dtstr(booked),dtstr(sched),status,status,channel,cancel_reason])
    if status=='Attended':
        arrival=sched+timedelta(minutes=int(random.gauss(-2,15)))
        checkin=max(arrival,sched-timedelta(minutes=45))
        consult_start=max(sched+timedelta(minutes=max(0,int(random.gauss(12,18)))),checkin)
        consult_end=consult_start+timedelta(minutes=max(8,int(random.gauss(18,7))))
        depart=consult_end+timedelta(minutes=max(5,int(random.gauss(28,20))))
        eid=rid('ENC',len(encounter_rows)+1)
        doc=next(d for d in doctors if d[0]==s[2])
        payer=next(p[4] for p in patients if p[0]==patient)
        encounter_rows.append([eid,patient,'OPD',doc[3],payer,dtstr(arrival),dtstr(depart),'Completed',aid,doc[0]])
        for ename,ets in [('PATIENT_ARRIVED',arrival),('CHECK_IN_COMPLETED',checkin),('CONSULTATION_STARTED',consult_start),('CONSULTATION_COMPLETED',consult_end),('ENCOUNTER_DEPARTED',depart)]:
            encounter_events.append([rid('EVT',len(encounter_events)+1),eid,ename,dtstr(ets),doc[3],doc[0]])

# Admissions and bed intervals/discharge plans/tasks
admission_requests=[]; bed_intervals=[]; discharge_plans=[]; task_instances=[]
occupied_beds=defaultdict(list)
for i in range(1,4001):
    patient=random.choice(patient_ids); req=rand_dt(); dept=random.choice(departments[:18])[0]
    approved=req+timedelta(minutes=max(10,int(random.gauss(45,30))))
    allocated=approved+timedelta(minutes=max(5,int(random.gauss(55,45))))
    cancelled=random.random()<0.06
    status='Cancelled' if cancelled else 'Admitted'
    bed=random.choice(beds)[0]; payer=next(p[4] for p in patients if p[0]==patient)
    admission_requests.append([rid('ADM',i),patient,dtstr(req),dtstr(approved),'' if cancelled else dtstr(allocated),status,dept,bed,payer])
    if not cancelled:
        los=max(1,min(20,int(random.lognormvariate(1.1,0.65))))
        discharge=allocated+timedelta(days=los,hours=random.randint(4,14))
        if discharge>END: discharge=END
        eid=rid('ENC',len(encounter_rows)+1)
        encounter_rows.append([eid,patient,'IPD',dept,payer,dtstr(allocated),dtstr(discharge),'Completed',rid('ADM',i),''])
        bed_intervals.append([rid('BSI',len(bed_intervals)+1),bed,'Occupied','',dtstr(allocated),dtstr(discharge),1,eid])
        clean_start=discharge+timedelta(minutes=random.randint(5,35)); clean_end=clean_start+timedelta(minutes=max(15,int(random.gauss(38,15))))
        bed_intervals.append([rid('BSI',len(bed_intervals)+1),bed,'Cleaning','',dtstr(discharge),dtstr(clean_end),1,eid])
        plan_time=discharge-timedelta(hours=random.randint(6,36)); expected=discharge-timedelta(hours=random.randint(-2,4))
        dpid=rid('DSP',len(discharge_plans)+1)
        discharge_plans.append([dpid,eid,dtstr(plan_time),dtstr(expected),dtstr(discharge),1,'Completed'])
        deps=[('Doctor Clearance','Doctor'),('Nursing Clearance','Nurse'),('Pharmacy Clearance','Pharmacist'),('Billing Clearance','Billing Executive'),('Transport Clearance','Porter')]
        for dep,role in deps:
            st=plan_time+timedelta(minutes=random.randint(0,180)); dur=max(10,int(random.gauss(75 if dep=='Billing Clearance' else 45,35)))
            due=st+timedelta(minutes=60); complete=st+timedelta(minutes=dur)
            owner = random.choice(doctors)[0] if role=='Doctor' else random.choice([x[0] for x in staff if x[2]==role])
            task_instances.append([rid('TSK',len(task_instances)+1),dpid,dep,owner,dtstr(st),dtstr(due),dtstr(complete),'Completed'])

# OT sessions and procedure cases
ot_sessions=[]; procedures=[]
ot_rooms=[f'OT{i:02d}' for i in range(1,9)]
for day_offset in range((END.date()-START.date()).days+1):
    d=START.date()+timedelta(days=day_offset)
    if d.weekday()<6:
        for room in ot_rooms:
            if random.random()<0.72:
                st=datetime.combine(d,datetime.min.time())+timedelta(hours=8)
                sid=rid('OTS',len(ot_sessions)+1)
                ot_sessions.append([sid,room,dtstr(st),dtstr(st+timedelta(hours=10)),random.choice(specialties[3:11])[0],'Completed'])
                ncases=random.randint(1,4); cursor=st+timedelta(minutes=max(0,int(random.gauss(25,20))))
                for _ in range(ncases):
                    duration=max(45,int(random.gauss(120,45))); planned=cursor
                    actual=planned+timedelta(minutes=max(0,int(random.gauss(12,18))))
                    end=actual+timedelta(minutes=duration)
                    if end>st+timedelta(hours=11): break
                    surgeon=random.choice(doctors[15:55])[0]
                    procedures.append([rid('CAS',len(procedures)+1),sid,room,random.choice(['Minor','Intermediate','Major']),surgeon,dtstr(planned),dtstr(planned+timedelta(minutes=duration)),dtstr(actual),dtstr(end),'Completed'])
                    cursor=end+timedelta(minutes=max(15,int(random.gauss(30,12))))

# Charges and invoices
charges=[]; invoices=[]; auths=[]; claims=[]; payments=[]; allocations=[]; ar=[]
encounters_for_billing=encounter_rows
charge_id=1; inv_id=1; claim_id=1; pay_id=1; alloc_id=1
service_codes=['CONSULT','LAB-CBC','LAB-CHEM','RAD-XRAY','RAD-CT','PHARM','ROOM','NURSING','PROC-MINOR','PROC-MAJOR']
service_base={'CONSULT':800,'LAB-CBC':450,'LAB-CHEM':900,'RAD-XRAY':750,'RAD-CT':6500,'PHARM':1200,'ROOM':3500,'NURSING':1200,'PROC-MINOR':15000,'PROC-MAJOR':85000}
for e in encounters_for_billing:
    eid,patient,etype,dept,payer,arr,dep,status,ref,doc=e
    arrdt=datetime.strptime(arr,'%Y-%m-%d %H:%M:%S'); depdt=datetime.strptime(dep,'%Y-%m-%d %H:%M:%S')
    codes=['CONSULT'] if etype=='OPD' else ['ROOM','NURSING','PHARM']
    if random.random()<0.45: codes.append(random.choice(['LAB-CBC','LAB-CHEM']))
    if random.random()<0.18: codes.append(random.choice(['RAD-XRAY','RAD-CT']))
    if etype=='IPD' and random.random()<0.25: codes.append(random.choice(['PROC-MINOR','PROC-MAJOR']))
    gross=0
    for code in codes:
        amount=round(service_base[code]*random.uniform(0.85,1.25),2); net=round(amount*random.uniform(0.9,1.0),2); gross+=net
        post=depdt+timedelta(minutes=max(0,int(random.gauss(35,45))))
        charges.append([rid('CHG',charge_id),eid,ref,doc,code,amount,net,dtstr(post),dept]); charge_id+=1
    final=depdt+timedelta(minutes=max(10,int(random.gauss(65,50))))
    iid=rid('INV',inv_id); inv_id+=1
    invoices.append([iid,eid,round(gross/0.95,2),round(gross,2),dtstr(final),payer,'Finalised'])
    payer_type=next(p[2] for p in payers if p[0]==payer)
    if payer_type!='Cash':
        auth_sub=arrdt-timedelta(hours=random.randint(1,48)); auth_dec=auth_sub+timedelta(minutes=max(15,int(random.gauss(180,150))))
        astatus=weighted(['Approved','Partially Approved','Rejected'],[82,12,6])
        auths.append([rid('AUT',len(auths)+1),iid,payer,dtstr(auth_sub),dtstr(auth_dec),astatus,'' if astatus=='Approved' else random.choice(['Coverage limit','Missing document','Plan exclusion'])])
        ready=final+timedelta(hours=random.randint(2,48)); submitted=ready+timedelta(hours=max(1,int(random.gauss(30,35))))
        adjud=submitted+timedelta(days=max(2,int(random.gauss(18,10))))
        cstatus=weighted(['Paid','Partially Paid','Denied','Pending'],[58,20,10,12])
        denied=round(gross*random.uniform(0.1,1.0),2) if cstatus=='Denied' else 0
        approved=round(gross*(random.uniform(0.72,0.98) if cstatus!='Denied' else 0),2)
        paid=round(approved*(1 if cstatus=='Paid' else random.uniform(0.5,0.9) if cstatus=='Partially Paid' else 0),2)
        cid=rid('CLM',claim_id); claim_id+=1
        claims.append([cid,iid,payer,dtstr(ready),dtstr(submitted),dtstr(adjud) if cstatus!='Pending' else '',cstatus,round(gross,2),approved,paid,random.choice(['Coding mismatch','Authorization gap','Documentation query','Package variance']) if cstatus=='Denied' else ''])
        if paid>0:
            pdt=adjud+timedelta(days=random.randint(0,5)); pid=rid('PAYM',pay_id); pay_id+=1
            payments.append([pid,payer,paid,dtstr(pdt),'Bank Transfer'])
            allocations.append([rid('ALC',alloc_id),pid,cid,iid,paid,dtstr(pdt)]); alloc_id+=1
        outstanding=max(0,round(gross-paid,2)); age=max(0,(END.date()-final.date()).days)
        ar.append([END.date().isoformat(),iid,cid,payer,outstanding,age,(final.date()+timedelta(days=45)).isoformat()])

# Doctor payouts by month
payouts=[]
rev_by_doc_month=defaultdict(float)
for c in charges:
    if c[3]: rev_by_doc_month[(c[3],c[7][:7])]+=float(c[6])
for (doc,period),rev in rev_by_doc_month.items():
    calc=round(rev*random.uniform(0.18,0.32),2); val=round(calc*random.uniform(0.98,1.0),2); approved=val
    ps=datetime.strptime(period+'-01','%Y-%m-%d')+timedelta(days=35+random.randint(0,8))
    payouts.append([rid('DPO',len(payouts)+1),doc,period,calc,val,approved,dtstr(ps-timedelta(days=5)),dtstr(ps),'Paid'])

# Feedback, complaints, signals, actions
feedback=[]
for i,e in enumerate(random.sample(encounter_rows,min(8000,len(encounter_rows))),1):
    score=weighted([1,2,3,4,5],[3,5,14,38,40]); submitted=datetime.strptime(e[6],'%Y-%m-%d %H:%M:%S')+timedelta(hours=random.randint(1,72))
    feedback.append([rid('FDB',i),e[0],score,random.choice(['Registration','Consultation','Diagnostics','Pharmacy','Billing','Discharge']),dtstr(submitted),random.choice(['SMS','App','Email']),random.choice(['Waiting time','Staff courtesy','Communication','Billing clarity','Cleanliness'])])
complaints=[]
for i,e in enumerate(random.sample(encounter_rows,min(1200,len(encounter_rows))),1):
    created=datetime.strptime(e[6],'%Y-%m-%d %H:%M:%S')+timedelta(hours=random.randint(1,96)); ack=created+timedelta(minutes=max(5,int(random.gauss(90,80)))); resolved=ack+timedelta(hours=max(1,int(random.gauss(30,28))))
    complaints.append([rid('CMP',i),e[0],dtstr(created),dtstr(ack),dtstr(resolved),random.choice(['Waiting Time','Billing','Staff Behaviour','Cleanliness','Communication']),weighted(['Low','Medium','High','Critical'],[45,35,16,4]),random.choice(staff)[0],'Resolved'])
signals=[]; actions=[]
for i in range(1,3501):
    created=rand_dt(); severity=weighted(['Low','Medium','High','Critical'],[30,42,22,6]); kpi=random.choice(['EXE-001','EXE-003','EXE-004','EXE-006','EXE-007','BED-005','OPD-009','OT-004','RCM-012','PX-006'])
    validation=weighted(['True Positive','False Positive','Pending'],[78,8,14]); sid=rid('SIG',i)
    signals.append([sid,kpi,random.choice(['Hospital','Department','Doctor','Payer','Ward']),dtstr(created),severity,weighted(['Open','Acknowledged','Closed'],[15,15,70]),validation])
    if validation=='True Positive' and random.random()<0.72:
        due=created+timedelta(hours=random.choice([2,4,8,24,48])); closed=due+timedelta(hours=int(random.gauss(-2,10)))
        status='Closed' if closed<END and random.random()<0.82 else 'Open'
        expected=round(random.uniform(5000,250000),2); actual=round(expected*random.uniform(0.3,1.2),2) if status=='Closed' else 0
        actions.append([rid('ACT',len(actions)+1),sid,random.choice(staff)[0],dtstr(due),dtstr(closed) if status=='Closed' else '',status,expected,actual,'Evidence attached' if status=='Closed' else ''])

# Date dimension
dates=[]
d=START.date()
while d<=END.date():
    dates.append([d.isoformat(),d.year,(d.month-1)//3+1,d.month,d.strftime('%B'),d.isocalendar().week,d.weekday()+1,d.strftime('%A'),1 if d.weekday()>=5 else 0])
    d+=timedelta(days=1)

# Write files
files=[]
files.append(write_csv('hospital',['hospital_id','hospital_name','description','timezone'],hospital))
files.append(write_csv('facility',['facility_id','hospital_id','facility_name'],facilities))
files.append(write_csv('department',['department_id','hospital_id','facility_id','department_name','group_name'],departments))
files.append(write_csv('specialty',['specialty_id','specialty_name','department_id'],specialties))
files.append(write_csv('doctor',['doctor_id','doctor_name','specialty_id','department_id','grade','fte','status'],doctors))
files.append(write_csv('staff',['staff_id','staff_name','role','department_id','default_shift','status'],staff))
files.append(write_csv('payer',['payer_id','payer_name','payer_type','tpa_id'],payers))
files.append(write_csv('corporate',['corporate_id','corporate_name','payer_id','industry'],corporates))
files.append(write_csv('bed_master',['bed_id','facility_id','ward_name','room_no','bed_type','operational_flag'],beds))
files.append(write_csv('patient',['patient_id','patient_name','date_of_birth','gender','payer_id','city','blood_group'],patients))
files.append(write_csv('date_dimension',['date_key','year','quarter','month','month_name','iso_week','day_of_week','day_name','is_weekend'],dates))
files.append(write_csv('doctor_session',['session_id','doctor_id','department_id','location_id','planned_start','planned_end','actual_start','actual_end','status'],sessions))
files.append(write_csv('appointment_slot',['slot_id','session_id','doctor_id','start_ts','end_ts','published_flag','booking_status','visit_type'],slots))
files.append(write_csv('appointment',['appointment_id','slot_id','patient_id','booked_ts','scheduled_ts','status','attendance_status','channel','cancel_reason'],appointments))
files.append(write_csv('encounter',['encounter_id','patient_id','encounter_type','department_id','payer_id','arrival_ts','departure_ts','status','source_reference_id','doctor_id'],encounter_rows))
files.append(write_csv('encounter_event',['event_id','encounter_id','event_type','event_ts','department_id','actor_id'],encounter_events))
files.append(write_csv('admission_request',['admission_id','patient_id','request_ts','approved_ts','allocated_ts','status','department_id','bed_id','payer_id'],admission_requests))
files.append(write_csv('bed_status_interval',['bed_status_interval_id','bed_id','status','block_reason','start_ts','end_ts','operational_flag','encounter_id'],bed_intervals))
files.append(write_csv('discharge_plan',['discharge_plan_id','encounter_id','plan_created_ts','expected_release_ts','actual_release_ts','planned_flag','status'],discharge_plans))
files.append(write_csv('task_instance',['task_id','process_id','task_type','owner_id','start_ts','due_ts','complete_ts','status'],task_instances))
files.append(write_csv('ot_session',['ot_session_id','ot_id','staffed_start','staffed_end','specialty_id','status'],ot_sessions))
files.append(write_csv('procedure_case',['case_id','ot_session_id','ot_id','procedure_group','surgeon_id','planned_start','planned_end','actual_start','actual_end','status'],procedures))
files.append(write_csv('charge_line',['charge_line_id','encounter_id','service_event_id','doctor_id','service_code','gross_amount','net_amount','posting_ts','department_id'],charges))
files.append(write_csv('invoice',['invoice_id','encounter_id','gross_billed','net_billed','finalised_ts','payer_id','status'],invoices))
files.append(write_csv('authorization_request',['authorization_id','invoice_id','payer_id','submitted_ts','decision_ts','status','reason_code'],auths))
files.append(write_csv('claim',['claim_id','invoice_id','payer_id','ready_ts','submitted_ts','adjudicated_ts','status','billed_amount','approved_amount','paid_amount','denial_reason'],claims))
files.append(write_csv('payment',['payment_id','payer_id','payment_amount','payment_ts','payment_method'],payments))
files.append(write_csv('payment_allocation',['allocation_id','payment_id','claim_id','invoice_id','allocated_amount','allocation_ts'],allocations))
files.append(write_csv('ar_snapshot',['snapshot_date','invoice_id','claim_id','payer_id','outstanding_amount','age_days','due_date'],ar))
files.append(write_csv('doctor_payout',['payout_id','doctor_id','period_id','calculated_amount','validated_amount','approved_amount','validated_ts','approved_ts','status'],payouts))
files.append(write_csv('patient_feedback',['feedback_id','encounter_id','score','journey_stage','submitted_ts','channel','theme'],feedback))
files.append(write_csv('complaint',['complaint_id','encounter_id','created_ts','ack_ts','resolved_ts','category','priority','owner_id','status'],complaints))
files.append(write_csv('signal_instance',['signal_id','kpi_id','scope_type','created_ts','severity','status','validation_outcome'],signals))
files.append(write_csv('action_item',['action_id','signal_id','owner_id','due_ts','closed_ts','status','expected_benefit','actual_benefit','closure_evidence'],actions))

counts={os.path.basename(f).replace('.csv',''):sum(1 for _ in open(f,encoding='utf-8'))-1 for f in files}
with open(os.path.join(OUT,'dataset_manifest.json'),'w',encoding='utf-8') as f: json.dump({'seed':SEED,'period':[START.isoformat(),END.isoformat()],'counts':counts},f,indent=2)

readme=f'''# EDNS Hospital Synthetic Data\n\nGenerated with deterministic seed **{SEED}** for a 300-bed synthetic hospital.\n\n## Coverage\n- 12 months: {START.date()} to {END.date()}\n- 300 beds, 22 departments, 16 specialties, 75 doctors, 650 staff\n- 20,000 patients\n- Causally linked appointments, encounters, admissions, bed intervals, discharge tasks, OT cases, charges, invoices, claims, payments, AR, feedback, complaints, signals and actions\n\n## Important\nThis is synthetic, non-clinical operational data. It must not be used for clinical decision-making or patient care.\n\n## Load order\n1. hospital, facility, department, specialty, doctor, staff, payer, corporate, bed_master, patient, date_dimension\n2. doctor_session, appointment_slot, appointment, encounter, encounter_event\n3. admission_request, bed_status_interval, discharge_plan, task_instance\n4. ot_session, procedure_case\n5. charge_line, invoice, authorization_request, claim, payment, payment_allocation, ar_snapshot, doctor_payout\n6. patient_feedback, complaint, signal_instance, action_item\n\n## PostgreSQL bulk load\nUse COPY or an ETL tool. Example:\n```sql\nCOPY patient FROM '/data/patient.csv' WITH (FORMAT csv, HEADER true);\n```\n\n## Record counts\n'''+ '\n'.join([f'- {k}: {v:,}' for k,v in counts.items()])
with open(os.path.join(OUT,'README.md'),'w',encoding='utf-8') as f: f.write(readme)

# simple DDL generator inferred from csv headers: text columns, suitable staging schema
with open(os.path.join(OUT,'staging_schema.sql'),'w',encoding='utf-8') as f:
    f.write('CREATE SCHEMA IF NOT EXISTS edns_staging;\n')
    for path in files:
        name=os.path.basename(path)[:-4]
        with open(path,encoding='utf-8') as cf: headers=next(csv.reader(cf))
        cols=',\n  '.join([f'"{h}" text' for h in headers])
        f.write(f'\nDROP TABLE IF EXISTS edns_staging."{name}";\nCREATE TABLE edns_staging."{name}" (\n  {cols}\n);\n')

zip_path='/mnt/data/EDNS_Hospital_Synthetic_Data.zip'
with zipfile.ZipFile(zip_path,'w',zipfile.ZIP_DEFLATED) as z:
    for root,_,fs in os.walk(OUT):
        for fn in fs:
            p=os.path.join(root,fn); z.write(p,arcname=os.path.relpath(p,OUT))
print(json.dumps({'zip':zip_path,'counts':counts,'total_rows':sum(counts.values())},indent=2))
