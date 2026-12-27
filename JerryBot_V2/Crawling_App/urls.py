"""Crawling_App 의 URL 목록. 프로젝트 urls.py 가 /api/ 와 /Crawling_App/ 두 곳에 붙인다.

인증 방식이 두 가지로 갈린다.
    subscribers/*, companies/, postings/, <code>/  슬랙봇 전용. X-API-Key 헤더로 지킨다.
    jobs/*                                         사람이 브라우저로 쓴다. 슬랙 세션 쿠키로 지킨다.

맨 아래 <str:code>/ 가 남은 경로를 전부 삼키므로 새 경로는 반드시 그 위에 추가할 것.
"""

from django.urls import path, re_path

from . import views

urlpatterns = [
    path('companies/', views.company_list, name='company-list'),
    path('company_list/', views.company_list, name='company-list-legacy'),
    path('postings/', views.posting_list, name='posting-list'),

    # 슬랙 사용자 ID 모양(U·W 로 시작하는 대문자·숫자)만 받는다. 이 주소들은 처음 보는 ID 면 구독자를 만들므로,
    # 아무 글자나 받으면 쓰레기 행이 생긴다(분석 S-6).
    re_path(r'^subscribers/(?P<slack_user_id>[UW][A-Z0-9]{1,30})/$', views.subscriber_detail, name='subscriber-detail'),
    re_path(r'^subscribers/(?P<slack_user_id>[UW][A-Z0-9]{1,30})/keywords/$', views.subscriber_keywords, name='subscriber-keywords'),
    re_path(r'^subscribers/(?P<slack_user_id>[UW][A-Z0-9]{1,30})/matches/$', views.subscriber_matches, name='subscriber-matches'),

    # 웹 사용자용(슬랙 세션 쿠키 로그인). /api/jobs/... 로 Caddy 가 crawler-api 에 바로 붙인다.
    # 기업명 catch-all(<str:code>/)보다 반드시 먼저 와야 한다 — 안 그러면 "jobs" 를
    # 기업 코드로 착각해서 company_postings 로 빠진다.
    path('jobs/me/', views.web_me, name='web-me'),
    path('jobs/keywords/', views.web_keywords, name='web-keywords'),
    path('jobs/notify/', views.web_notify_toggle, name='web-notify-toggle'),
    path('jobs/llm-filter/', views.web_llm_filter, name='web-llm-filter'),
    path('jobs/prefs/', views.web_prefs, name='web-prefs'),
    path('jobs/companies/', views.web_companies, name='web-companies'),
    path('jobs/llm-key/', views.web_llm_key, name='web-llm-key'),
    path('jobs/gemini-key/', views.web_llm_key, name='web-gemini-key'),
    path('jobs/decisions/', views.web_decisions, name='web-decisions'),
    path('jobs/postings/', views.web_postings, name='web-postings'),
    path('jobs/requests/', views.web_crawl_requests, name='web-crawl-requests'),

    # 기업별 조회. 예전 /naver/, /kakao/ 경로와 한글 기업명(/네이버/)을 함께 받는다.
    # 앞의 경로들을 모두 삼키므로 반드시 마지막에 둘 것.
    path('<str:code>/', views.company_postings, name='company-postings'),
]
