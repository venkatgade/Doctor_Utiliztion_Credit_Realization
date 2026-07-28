from django.http import JsonResponse
from django.shortcuts import render


def index(request):
    context = {
        "summary_cards": [
            {"label": "Doctors in scope", "value": "24", "note": "seeded placeholder roster"},
            {"label": "Active review cycle", "value": "Q3 FY26", "note": "same deployment endpoint, new app"},
            {"label": "Status", "value": "Ready", "note": "doctor_performance now owns this stack"},
        ],
        "focus_areas": [
            "Monthly doctor scorecards",
            "Attendance and shift reliability",
            "Department-level review visibility",
        ],
    }
    return render(request, "doctor_performance/index.html", context)


def health_check(request):
    return JsonResponse(
        {
            "ok": True,
            "application": "doctor_performance",
            "project": "doctor-performance",
            "port": 8333,
        }
    )
