from django.contrib.auth import login
from django.contrib.auth.decorators import login_not_required
from django.contrib.auth.forms import UserCreationForm
from django.shortcuts import redirect, render

@login_not_required
def register(request):
    if request.user.is_authenticated:
        return redirect("today")
    form = UserCreationForm(request.POST if request.method == "POST" else None)
    if request.method == "POST" and form.is_valid():
        login(request, form.save())
        return redirect("today")
    return render(request, "auth.html", {"form": form, "signup": True})
