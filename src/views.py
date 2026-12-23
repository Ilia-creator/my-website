from django.shortcuts import render, redirect
from django.contrib.auth.decorators import login_required
from django.contrib.auth import login
from cms.models import CmsSlider
from price.models import PriceCard, PriceTable
from crm.forms import OrderForm
from users.forms import LoginForm, RegisterForm
from users.views_users import _safe_next


def home(request):
    return render(request, 'index.html')

def football(request):
    return render(request, 'football.html')

def swimming(request):
    return render(request, 'swimming.html')

def programming(request):
    return render(request, 'programming.html')

def music(request):
    return render(request, 'music.html')

def games(request):
    return render(request, 'games.html')

def games_to_play(request):
    return render(request, 'games-to-play.html')

def hamster_clicker(request):
    return render(request, 'clicker.html')

def art(request):
    return render(request, 'art.html')

def treasure(request):
    return render(request, 'treasure.html')

def error_page(request):
    return render(request, 'error-page.html')

def play_learn(request):
    return render(request, 'playLearn.html')


def shop(request):
    slider_list = CmsSlider.objects.all()
    price_cards = PriceCard.objects.all()
    price_table = PriceTable.objects.all()

    initial = {}
    if request.user.is_authenticated:
        initial = {'name': request.user.username, 'phone': request.user.phone}
    form = OrderForm(initial=initial)

    context = {
        'slider_list': slider_list,
        'price_cards': price_cards,
        'price_table': price_table,
        'form': form,
    }
    return render(request, 'shop.html', context)


@login_required(login_url='/shop/login/')
def shop_profile(request):
    return render(request, 'shop_profile.html', {'user': request.user})


def shop_login(request):
    if request.user.is_authenticated:
        return redirect('shop')
    if request.method == 'POST':
        form = LoginForm(data=request.POST)
        if form.is_valid():
            login(request, form.get_user())
            return redirect(_safe_next(request, default='/shop/'))  # только на страницы этого сайта
    else:
        form = LoginForm()
    return render(request, 'shop_login.html', {'form': form})


def shop_register(request):
    if request.user.is_authenticated:
        return redirect('shop')
    if request.method == 'POST':
        form = RegisterForm(request.POST)
        if form.is_valid():
            user = form.save()
            login(request, user)
            return redirect(_safe_next(request, default='/shop/'))  # только на страницы этого сайта
    else:
        form = RegisterForm()
    return render(request, 'shop_register.html', {'form': form})
