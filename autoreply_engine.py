#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AutoReplyEngine v1.0 — حسابات الرد التلقائي (الرد الأولي السريع)
[FEAT v4.4.26 AUTOREPLY-ACCOUNT] أمر المُشغّل 2026-11-20:

«الرد التلقائي هذا طبعاً بيكون اكثر من حساب اي طلب يرد عليه تلقائياً
برد مناسب ... الفكرة فقط السرعه في الرد ... فادخل عليه انا واتحاور
معاه لان البوت لايستطيع ان يتكلم مع الزبون بالسعر والتفاصيل»
(توضيح المُشغّل: نعمل كفريق — البوت يرسل الرسالة الأولى فقط، والعميل
يدخل المحادثة فيتكلم معه أحدنا نحن بالسعر والتفاصيل.)

المعمارية:
- حسابات مخصصة role='autoreply' (تُضاف من «🔐 تسجيل الدخول» → الزر
  الثالث «💬 حساب رد تلقائي») ترسل الرد الأول لصاحب الطلب المكتشف
  فور نشر تنبيه الطلب في قناة الطلبات — السرعة هي كامل الفكرة.
- كل حساب رد متاح يرسل للعميل بالتوازي، بنص مختلف عن بقية الحسابات
  ومناسب لموضوع الطلب. بعدها يتولى الفريق البشري المحادثة يدويًا.
- منع التكرار يكون لكل (طلب، حساب) ولكل (عميل، حساب) حتى لا تتسابق
  المهام أو يتكرر الإرسال من الحساب نفسه.

حدود الأمان (منع السبام — التزام صريح بحدود تيليجرام):
- سقف يومي/حساب: AUTOREPLY_DAILY_CAP (افتراضي 25 رسالة/يوم)
- فاصل أدنى بين إرسالين لنفس الحساب: AUTOREPLY_MIN_INTERVAL_S
  (افتراضي 240ث + عشوائية 0-60ث)
- تبريد لكل عميل/حساب: AUTOREPLY_CONTACT_COOLDOWN_H (افتراضي 24 ساعة) —
  لا يعيد الحساب نفسه الرد للعميل خلالها، ولا يحجب بقية الحسابات.
- FloodWaitError: نحترم المدة التي يطلبها تيليجرام نفسه؛ يتوقف الحساب
  المعني كامل المدة بينما تستمر بقية حسابات الرد المتاحة بشكل مستقل.
- لا يوجد هنا أي منطق «التفاف على حظر» أو تبديل حساب بسبب حظر —
  الحسابات تعمل كلها ضمن الحدود، والحظر الأصلي مسؤولية المُشغّل.
- نص التحية تحية صادقة بلا ادعاءات — بلا نقاط/فواصل (نمط المُشغّل)
  لأن الفريق البشري يكمل بعدها مباشرة.

الدمج: يُستدعى monitor.autoreply.greet(...) كـ fire-and-forget بعد نجاح
إرسال تنبيه الطلب (bot.py مسار REQUEST-PATH) — فشله غير قاتل إطلاقًا.
"""

import asyncio
import html as _htmlmod
import logging
import os
import random
import re
import time
from datetime import datetime, timedelta
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)


def _env_int(name: str, default: int) -> int:
    try:
        return int(str(os.getenv(name, '')).strip() or default)
    except Exception:
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = str(os.getenv(name, '')).strip().lower()
    if not raw:
        return default
    return raw in ('1', 'true', 'yes', 'on', 'y')


class AutoReplyEngine:
    """محرك الرد الأولي — رد سريع من كل حساب رد متاح.

    كل الطرق غير قاتلة: أي فشل يُسجل ويُتخطى (التنبيه الأصلي في قناة
    الطلبات وزر 🔴 التواصل اليدوي يبقيان المسار الاحتياطي الدائم).
    """

    def __init__(self, monitor):
        # مرجع خفيف للـ Monitor (db + user_clients) — لا نملكه
        self._m = monitor
        # --- إعدادات (env-overridable) ---
        self.enabled = _env_bool('AUTOREPLY_ENABLED', True)
        self.daily_cap = max(1, _env_int('AUTOREPLY_DAILY_CAP', 25))
        self.min_interval_s = max(30, _env_int('AUTOREPLY_MIN_INTERVAL_S', 240))
        self.contact_cooldown_h = max(1, _env_int('AUTOREPLY_CONTACT_COOLDOWN_H', 24))
        # رقم التواصل كما يظهر في صور الإثبات المعتمدة من المُشغّل.
        self.contact_phone = '+9677770309310'
        self.proofs_enabled = _env_bool('AUTOREPLY_PROOFS_ENABLED', True)
        self.proofs_dir = str(os.getenv(
            'AUTOREPLY_PROOFS_DIR',
            os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         'assets', 'autoreply_proofs'))).strip()
        # ألبوم واحد فقط للعميل خلال تبريد الرد، حتى لو نجحت عدة حسابات.
        # الحجز متزامن قبل أي await لمنع سباق طلبين مختلفين للعميل نفسه.
        self._proof_inflight = set()
        self._proof_sent: Dict[int, datetime] = {}
        # --- حالة الحسابات ---
        # phone → عدد المرسل اليوم (يُصفَّر مع اليوم الجديد)
        self._sent_today: Dict[str, int] = {}
        # phone → أول وقت مسموح للإرسال التالي (فاصل/فيض)
        self._next_allowed: Dict[str, datetime] = {}
        # phone → آخر إرسال ناجح (للحالة)
        self._last_send: Dict[str, datetime] = {}
        # --- تبريد العملاء ---
        # (sender_id, phone) → وقت آخر رد ناجح من هذا الحساب للعميل.
        # فصل المفتاح لكل حساب هو ما يسمح لكل حسابات الرد بمخاطبة العميل
        # بردود مختلفة بدل أن يحجب أول إرسال جميع الحسابات الأخرى.
        self._contacted: Dict[tuple, datetime] = {}
        # منع سباق الطلبات/الحسابات. العلامات تُثبت بلا await ثم تُزال
        # في finally؛ لذلك لا يستطيع طلبان حجز الحساب نفسه معًا.
        self._request_inflight = set()
        self._request_done: Dict[tuple, float] = {}
        self._account_inflight = set()
        self._contact_inflight = set()
        # تدوير صياغات الردود مستقل عن اختيار الحسابات القديم.
        self._reply_rr = 0
        # round-robin القديم (محفوظ للتوافق مع الاستدعاءات الداخلية)
        self._rr = 0
        # [AUTOREPLY-READY v4.5.16] آخر تذكير للمُشغّل بغياب الحسابات
        self._noacc_last_remind: Optional[datetime] = None
        # يوم العدادات الحالي (YYYY-MM-DD)
        self._day = datetime.now().strftime('%Y-%m-%d')
        # --- إحصاءات (ذاكرة فقط — تُقرأ من /autoreply_status) ---
        self.stats = {
            'sent_total': 0,
            'skip_dedup': 0,
            'skip_no_accounts': 0,
            'skip_disabled': 0,
            'skip_entity': 0,
            'skip_privacy': 0,
            'skip_cap': 0,
            'flood_events': 0,
            'send_errors': 0,
            'proof_sent': 0,
            'proof_skip_dedup': 0,
            'proof_errors': 0,
        }

    # ------------------------------------------------------------------
    # ردود أولية خليجية بلا AI: كل موضوع له صياغات متعددة، وتُركَّب منها
    # قائمة كبيرة. في الطلب الواحد تأخذ الحسابات نصوصًا متتالية مختلفة،
    # وفي الطلبات التالية يدور الاختيار حتى لا تثبت صياغة حساب واحد.
    # ------------------------------------------------------------------

    _GREET_OPENINGS = (
        "السلام عليكم ورحمة الله",
        "السلام عليكم",
        "هلا والله",
        "حياك الله",
    )
    _GREET_GENERIC_BODIES = (
        "شفنا طلبك ونقدر نساعدك فيه",
        "وصلنا طلبك ونقدر نخدمك فيه",
        "حاضرين لطلبك ونقدر ننجزه لك باحتراف",
        "نقدر نساعدك باللي تحتاجه وفق المطلوب",
    )
    _GREET_GENERIC_CLOSINGS = (
        "ابشر اكتب لنا وش تحتاج بالضبط",
        "ابشر أرسل لنا التفاصيل كاملة",
        "وضح لنا المطلوب والموعد ونردك",
        "ارسل التفاصيل والفريق بيكمل معك",
    )
    _GREET_BY_TOPIC = (
        # (كلمات الموضوع، صيغ الإشارة للطلب، صيغ طلب التفاصيل)
        (('بحث', 'بحوث', 'مذكره', 'رساله ماجستير', 'مقترح بحث'),
         ("شفنا طلبك عن البحث ونقدر نجهزه لك باحتراف",
          "وصلنا طلب البحث ونقدر نساعدك فيه كامل أو أي جزء منه",
          "نقدر نخدمك في تجهيز البحث وفق التعليمات"),
         ("ابشر اكتب لنا الموضوع وعدد الصفحات",
          "أرسل موضوع البحث والتفاصيل والموعد",
          "وضح لنا المطلوب والجامعة وموعد التسليم")),
        (('بروجكتر', 'بروجكت', 'مشروع', 'بروزكت', 'project'),
         ("شفنا طلبك عن المشروع ونقدر ننجزه لك باحتراف",
          "وصلنا طلب المشروع ونقدر نجهزه كامل وفق المطلوب",
          "نقدر نساعدك بالمشروع أو بجزء محدد منه"),
         ("ابشر أرسل تفاصيل المشروع والتعليمات",
          "وضح لنا المطلوب والتخصص وموعد التسليم",
          "ارسل ملف المشروع والملاحظات المطلوبة")),
        (('تقرير', 'تقارير', 'report'),
         ("شفنا طلبك عن التقرير ونقدر نجهزه لك باحتراف",
          "وصلنا طلب التقرير ونقدر نساعدك بإعداده وفق المطلوب",
          "نقدر نخدمك في كتابة التقرير وتنسيقه"),
         ("ابشر وضح موضوع التقرير وعدد الصفحات",
          "أرسل موضوع التقرير والتعليمات والموعد",
          "اكتب لنا المطلوب والعناصر التي يغطيها التقرير")),
        (('واجب', 'واجبات', 'حل واجب', 'homework', 'اسايمنت', 'assignment'),
         ("شفنا طلبك عن الواجب ونقدر نساعدك بحله",
          "وصلنا طلب الواجب ونقدر نخدمك فيه وفق التعليمات",
          "نقدر نساعدك بالواجب ونوضح لك خطوات الحل"),
         ("ابشر أرسل الأسئلة واسم المادة والموعد",
          "وضح لنا المطلوب وارفع تعليمات الواجب",
          "اكتب لنا المادة والأسئلة المطلوبة بالتفصيل")),
        (('برزنتيشن', 'عرض تقديمي', 'بريزنتيشن', 'presentation', 'بوور بوينت', 'باور بوينت'),
         ("شفنا طلبك عن العرض التقديمي ونقدر نجهزه لك مع التصميم",
          "وصلنا طلب البرزنتيشن ونقدر نعده لك وفق المطلوب",
          "نقدر نساعدك بإعداد الشرائح وتنسيق العرض باحتراف"),
         ("ابشر وضح الموضوع وعدد الشرائح والموعد",
          "أرسل موضوع العرض والتعليمات ومدة العرض",
          "اكتب لنا المطلوب وهل تحتاج تصميم أو إلقاء")),
        (('اختبار', 'اختبارات', 'كويز', 'ميدترم', 'فاينل', 'امتحان', 'exam'),
         ("شفنا طلبك المتعلق بالاختبار ونقدر نساعدك بالمراجعة والتحضير",
          "وصلنا طلبك ونقدر نجهز لك مراجعة منظمة للمادة",
          "نقدر نساعدك بشرح المادة والتدرب على الأسئلة"),
         ("ابشر حدد المادة والموضوعات وموعد الاختبار",
          "أرسل المادة والمنهج والتفاصيل المطلوبة",
          "وضح لنا الموضوعات ونوع المساعدة التي تحتاجها")),
        (('تحليل', 'احصاء', 'spss', 'احصائي'),
         ("شفنا طلبك عن التحليل ونقدر نساعدك بإعداده باحتراف",
          "وصلنا طلب التحليل الإحصائي ونقدر نعمله وفق البيانات",
          "نقدر نخدمك بالتحليل وتفسير النتائج وتنسيقها"),
         ("ابشر أرسل البيانات ونوع التحليل والمطلوب",
          "وضح لنا البرنامج المطلوب والبيانات والموعد",
          "اكتب لنا الفرضيات والمتغيرات والتفاصيل")),
        (('ترجمه', 'ترجمة', 'translate'),
         ("شفنا طلبك عن الترجمة ونقدر ننجزها لك باحتراف",
          "وصلنا طلب الترجمة ونقدر نساعدك مع الحفاظ على المعنى",
          "نقدر نخدمك بترجمة النص ومراجعته لغويًا"),
         ("ابشر حدد اللغة وعدد الكلمات والموعد",
          "أرسل النص واللغة المطلوبة والتفاصيل",
          "وضح لنا نوع المحتوى واللغتين وموعد التسليم")),
    )

    @staticmethod
    def _normalize_topic_text(value: str) -> str:
        """تطبيع خفيف يلتقط الاختلافات الإملائية بلا أي خدمة خارجية."""
        t = str(value or '').lower()
        t = re.sub(r'[\u064B-\u065F\u0670\u0640]', '', t)
        t = re.sub(r'[أإآ]', 'ا', t)
        return t.replace('ة', 'ه').replace('ى', 'ي')

    def _greeting_candidates(self, raw_text: str) -> List[str]:
        """يبني صياغات مختلفة وكلها مرتبطة بموضوع الطلب نفسه."""
        t = self._normalize_topic_text(raw_text)
        bodies = self._GREET_GENERIC_BODIES
        closings = self._GREET_GENERIC_CLOSINGS
        for keywords, topic_bodies, topic_closings in self._GREET_BY_TOPIC:
            if any(self._normalize_topic_text(k) in t for k in keywords):
                bodies, closings = topic_bodies, topic_closings
                break
        out: List[str] = []
        seen = set()
        for body in bodies:
            for closing in closings:
                for opening in self._GREET_OPENINGS:
                    text = re.sub(
                        r'\s+', ' ', f'{opening} {body} {closing}').strip()
                    if text not in seen:
                        seen.add(text)
                        out.append(text)
        return out

    def greeting_plan(self, raw_text: str, count: int) -> List[str]:
        """يعيد count ردود مختلفة؛ لا يتكرر النص بين حسابات الطلب."""
        try:
            count = max(0, int(count))
        except Exception:
            count = 0
        if not count:
            return []
        candidates = self._greeting_candidates(raw_text)
        if not candidates:
            return []
        # الحسابات الحالية أقل بكثير من هذه القائمة، لكن التوسعة تضمن
        # عدم تكرار النص حتى لو أضاف المشغل أسطولًا كبيرًا لاحقًا.
        if count > len(candidates):
            base = list(candidates)
            for suffix in (' وفريقنا جاهز لخدمتك', ' وبنردك بأسرع وقت',
                           ' ونحن معك خطوة بخطوة'):
                candidates.extend(text + suffix for text in base)
                if len(candidates) >= count:
                    break
        count = min(count, len(candidates))
        start = self._reply_rr % len(candidates)
        self._reply_rr = (self._reply_rr + count) % len(candidates)
        # النص يتغير حسب الموضوع والحساب، بينما يبقى رقم التواصل ثابتًا
        # وواضحًا. السعر والتفاصيل النهائية لا يقررهما الرد الآلي.
        return [
            f"{candidates[(start + i) % len(candidates)]}\n\n"
            f"للتواصل المباشر: {self.contact_phone}\n"
            "السعر والتفاصيل النهائية يكملها معك الفريق"
            for i in range(count)
        ]

    def pick_greeting(self, raw_text: str) -> str:
        """واجهة التوافق القديمة: تختار ردًا واحدًا من الخطة نفسها."""
        planned = self.greeting_plan(raw_text, 1)
        return planned[0] if planned else (
            f"{self._GREET_GENERIC_BODIES[0]}\n\n"
            f"للتواصل المباشر: {self.contact_phone}")

    # ------------------------------------------------------------------
    # الحسابات
    # ------------------------------------------------------------------

    async def _autoreply_accounts(self) -> List[Dict]:
        """حسابات role='autoreply' المتصلة فعليًا (لديها client حي)."""
        out: List[Dict] = []
        try:
            accounts = await self._m.db.get_watchers_by_role('autoreply')
        except Exception as e:
            logger.debug(f"[AUTOREPLY] list accounts failed: {e}")
            return out
        clients = getattr(self._m, 'user_clients', None) or {}
        for acc in accounts or []:
            phone = str(acc.get('phone') or '')
            client = clients.get(phone)
            if phone and client is not None:
                try:
                    if client.is_connected():
                        out.append({'phone': phone, 'client': client})
                except Exception:
                    pass
        return out

    def _rollover_day_if_needed(self):
        _today = datetime.now().strftime('%Y-%m-%d')
        if _today != self._day:
            self._day = _today
            self._sent_today.clear()

    def _account_available(self, phone: str, now: datetime) -> bool:
        if self._sent_today.get(phone, 0) >= self.daily_cap:
            return False
        nxt = self._next_allowed.get(phone)
        if nxt and now < nxt:
            return False
        return True

    def _pick_account(self, accounts: List[Dict]) -> Optional[Dict]:
        """round-robin بين الحسابات المتاحة (داخل الحدود)."""
        now = datetime.now()
        avail = [a for a in accounts if self._account_available(a['phone'], now)]
        if not avail:
            return None
        self._rr += 1
        return avail[self._rr % len(avail)]

    def _prune_contacted(self):
        """إبقاء ذاكرة تبريد العملاء والألبومات محدودة (أسبوع)."""
        if len(self._contacted) > 5000 or len(self._proof_sent) > 5000:
            cutoff = datetime.now() - timedelta(days=7)
            for key in [k for k, t in self._contacted.items() if t < cutoff]:
                self._contacted.pop(key, None)
            for key in [k for k, t in self._proof_sent.items() if t < cutoff]:
                self._proof_sent.pop(key, None)

    def _proof_files(self) -> List[str]:
        """أصول محلية فقط؛ بحد أقصى عشر صور لألبوم Telethon واحد."""
        if not self.proofs_enabled or not self.proofs_dir:
            return []
        try:
            allowed = {'.jpg', '.jpeg', '.png', '.webp'}
            files = [
                os.path.join(self.proofs_dir, name)
                for name in sorted(os.listdir(self.proofs_dir))
                if os.path.isfile(os.path.join(self.proofs_dir, name))
                and os.path.splitext(name)[1].lower() in allowed
            ]
            return files[:10]
        except Exception as e:
            logger.debug(f"[AUTOREPLY] proof assets unavailable: {e}")
            return []

    def _prune_request_done(self, now_mono: Optional[float] = None):
        """منع تكرار الطلب 24 ساعة مع سقف ذاكرة ثابت للطلبات المنتهية."""
        now_mono = time.monotonic() if now_mono is None else now_mono
        cutoff = now_mono - 86400
        for key in [k for k, ts in self._request_done.items() if ts < cutoff]:
            self._request_done.pop(key, None)
        if len(self._request_done) > 10000:
            oldest = sorted(
                self._request_done.items(), key=lambda item: item[1])
            for key, _ in oldest[:len(self._request_done) - 10000]:
                self._request_done.pop(key, None)

    # ------------------------------------------------------------------
    # زرع الكيان — كي يستطيع حساب الرد مخاطبة العميل مباشرة حتى لو لم
    # يكن يشاركه مجموعة: نسخ الكيان (مع access hash) من جلسة حساب
    # الالتقاط إلى جلسة حساب الرد. (نمط Telethon القياسي، بلا رسائل.)
    # ------------------------------------------------------------------

    async def _resolve_entity(self, ar_client, sender_id: int, source_phone: str,
                              username: str = ''):
        """يحل العميل بالمعرف وusername معًا ثم يزرع الكيان عند الحاجة.

        كانت username تصل إلى greet ولا تُستخدم؛ لذلك كان فشل access hash
        يوقف الرد رغم وجود عنوان عام صالح. الآن يجري المساران بالتوازي،
        ولا يعتمد النجاح على حساب الالتقاط وحده.
        """
        uname = str(username or '').strip().lstrip('@')
        targets = [int(sender_id)]
        if uname:
            targets.append(uname)

        async def _try_targets(client, timeout_s):
            tasks = []
            pending = set()
            for target in targets:
                try:
                    tasks.append(asyncio.create_task(client.get_entity(target)))
                except Exception:
                    continue
            if not tasks:
                return None
            pending = set(tasks)
            deadline = asyncio.get_running_loop().time() + timeout_s
            try:
                # أول حل ناجح يكفي؛ لا ننتظر مهلة المعرف إذا نجح username
                # فورًا، ونلغي المحاولات المتبقية حتى لا تبقى بالخلفية.
                while pending:
                    remaining = max(0, deadline - asyncio.get_running_loop().time())
                    if remaining <= 0:
                        break
                    done, pending = await asyncio.wait(
                        pending, timeout=remaining,
                        return_when=asyncio.FIRST_COMPLETED)
                    if not done:
                        break
                    first_entity = None
                    for task in done:
                        try:
                            ent = task.result()
                        except Exception:
                            continue
                        if ent is not None and first_entity is None:
                            first_entity = ent
                    # استهلك نتائج كل المهام المنتهية أولًا حتى لا يبقى
                    # استثناء غير مقروء عندما يسبق أحد الحلين الآخر.
                    if first_entity is not None:
                        return first_entity
                return None
            finally:
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)

        try:
            ent = await _try_targets(ar_client, 3)
            if ent is not None:
                return ent
        except Exception:
            pass

        # زرع من حساب الالتقاط الذي رأى المرسل ويحمل access hash.
        try:
            clients = getattr(self._m, 'user_clients', None) or {}
            src = clients.get(str(source_phone or ''))
            if src is None or not getattr(
                    src, 'is_connected', lambda: False)():
                src = None
                for c in clients.values():
                    try:
                        if c is not None and c.is_connected():
                            src = c
                            break
                    except Exception:
                        continue
            if src is None:
                return None
            ent = await _try_targets(src, 4)
            if ent is None:
                return None
            sess = getattr(ar_client, 'session', None)
            if sess is not None and hasattr(sess, 'process_entities'):
                sess.process_entities(ent)
            return await _try_targets(ar_client, 3)
        except Exception as e:
            logger.debug(f"[AUTOREPLY] entity plant failed uid={sender_id}: {e}")
            return None

    # ------------------------------------------------------------------
    # النقطة الرئيسية — تُستدعى بعد نشر تنبيه الطلب (fire-and-forget)
    # ------------------------------------------------------------------

    async def _floodwait_blocked(self, phone: str) -> bool:
        """فحص التقييد المشترك بلا جعل عطل قاعدة البيانات يوقف الرد."""
        try:
            fwm = getattr(self._m, 'floodwait_mgr', None)
            if fwm is None:
                return False
            blocked, remaining = await fwm.is_blocked(phone)
            if blocked:
                logger.info(
                    f"[AUTOREPLY] phone={phone} floodwait-blocked "
                    f"({remaining}s left) — skipped, no attempt")
                return True
        except Exception:
            pass
        return False

    async def _send_greeting(self, acc: Dict, text: str, sid: int,
                             username: str, chat_id: int, msg_id: int,
                             source_phone: str) -> bool:
        """إرسال مستقل لحساب واحد؛ فشله لا يلغي مهام الحسابات الأخرى."""
        phone, client = acc['phone'], acc['client']
        contact_key = (sid, phone)
        try:
            ent = await self._resolve_entity(
                client, sid, source_phone, username)
            if ent is None:
                self.stats['skip_entity'] += 1
                return False

            await asyncio.wait_for(client.send_message(ent, text), timeout=12)

            now = datetime.now()
            self._sent_today[phone] = self._sent_today.get(phone, 0) + 1
            self._next_allowed[phone] = now + timedelta(
                seconds=self.min_interval_s + random.randint(0, 60))
            self._last_send[phone] = now
            self._contacted[contact_key] = now
            self.stats['sent_total'] += 1
            logger.info(
                f"[AUTOREPLY] ✅ greeting sent uid={sid} "
                f"from={phone} chat={chat_id} msg={msg_id} "
                f"today={self._sent_today[phone]}/{self.daily_cap}")
            return True

        except Exception as e:
            ename = type(e).__name__
            estr = str(e) or ''
            if 'FloodWait' in ename or 'FLOOD_WAIT' in estr.upper():
                try:
                    wait_s = int(getattr(e, 'seconds', 0) or 60)
                except Exception:
                    wait_s = 60
                # احترام المدة كاملة +30ث، وتسجيلها لكل مسارات الحساب.
                self._next_allowed[phone] = (
                    datetime.now() + timedelta(seconds=wait_s + 30))
                try:
                    fwm = getattr(self._m, 'floodwait_mgr', None)
                    if fwm is not None:
                        await fwm.block(phone, wait_s + 30)
                except Exception:
                    pass
                self.stats['flood_events'] += 1
                logger.warning(
                    f"[AUTOREPLY] FloodWait {wait_s}s on {phone} — "
                    "full duration registered in DB, account paused "
                    "(no retry on this account)")
                await self._notify_team_flood(
                    phone, wait_s + 30, f"FloodWait {wait_s} ثانية")
                return False

            if 'PeerFlood' in ename or 'PEER_FLOOD' in estr.upper():
                self._next_allowed[phone] = (
                    datetime.now() + timedelta(hours=24))
                try:
                    fwm = getattr(self._m, 'floodwait_mgr', None)
                    if fwm is not None:
                        await fwm.block(phone, 86400)
                except Exception:
                    pass
                self.stats['flood_events'] += 1
                logger.warning(
                    f"[AUTOREPLY] PeerFlood on {phone} — paused 24h "
                    "(حد تلغرام — الحساب يرتاح، لا إعادة محاولة)")
                await self._notify_team_flood(
                    phone, 86400, "PeerFlood — 24 ساعة كاملة")
                return False

            if 'UserPrivacyRestricted' in ename or 'privacy' in estr.lower():
                self.stats['skip_privacy'] += 1
                logger.info(
                    f"[AUTOREPLY] uid={sid} PM restricted via {phone} — "
                    "other accounts continue")
                return False

            self.stats['send_errors'] += 1
            logger.warning(
                f"[AUTOREPLY] send failed via {phone}: {ename}: {estr}")
            return False
        finally:
            # تحرير الحجز دائمًا، بما فيه Timeout وFloodWait والإلغاء.
            self._account_inflight.discard(phone)
            self._contact_inflight.discard(contact_key)

    async def _send_proof_album(self, acc: Dict, sid: int, username: str,
                                source_phone: str) -> bool:
        """يرسل ألبومًا واحدًا بعد نجاح نص، ولا يؤثر فشله في ذلك النص.

        الاختيار يتم من حساب نجحت رسالته فعلًا. مفتاح العميل — لا مفتاح
        الحساب — هو ما يمنع الألبومات المتكررة من بقية حسابات الرد.
        """
        phone, client = acc['phone'], acc['client']
        reserved = False
        try:
            if not self.proofs_enabled:
                return False
            files = self._proof_files()
            if not files:
                self.stats['proof_errors'] += 1
                logger.warning("[AUTOREPLY] proof album skipped: no readable assets")
                return False

            now = datetime.now()
            last = self._proof_sent.get(sid)
            if sid in self._proof_inflight or (
                    last and now - last < timedelta(hours=self.contact_cooldown_h)):
                self.stats['proof_skip_dedup'] += 1
                return False
            # لا يوجد await بين الفحص والحجز؛ لا يمكن لمهمتين اجتيازه معًا.
            self._proof_inflight.add(sid)
            reserved = True

            ent = await self._resolve_entity(client, sid, source_phone, username)
            if ent is None:
                self.stats['proof_errors'] += 1
                return False
            caption = (
                "نماذج من آراء العملاء والدرجات\n"
                f"للتواصل المباشر: {self.contact_phone}"
            )
            await asyncio.wait_for(
                client.send_file(ent, files, caption=caption), timeout=60)
            self._proof_sent[sid] = datetime.now()
            self.stats['proof_sent'] += 1
            logger.info(
                f"[AUTOREPLY] ✅ proof album sent uid={sid} from={phone} "
                f"files={len(files)}")
            return True
        except Exception as e:
            ename = type(e).__name__
            estr = str(e) or ''
            # قيود تيليجرام على الحساب تنطبق على الصور أيضًا؛ لا نعيد
            # المحاولة من حساب آخر ولا نحول فشل الألبوم إلى فشل الرد.
            if 'FloodWait' in ename or 'FLOOD_WAIT' in estr.upper():
                try:
                    wait_s = int(getattr(e, 'seconds', 0) or 60)
                except Exception:
                    wait_s = 60
                self._next_allowed[phone] = (
                    datetime.now() + timedelta(seconds=wait_s + 30))
                try:
                    fwm = getattr(self._m, 'floodwait_mgr', None)
                    if fwm is not None:
                        await fwm.block(phone, wait_s + 30)
                except Exception:
                    pass
                self.stats['flood_events'] += 1
                await self._notify_team_flood(
                    phone, wait_s + 30, f"FloodWait أثناء الصور {wait_s} ثانية")
            elif 'PeerFlood' in ename or 'PEER_FLOOD' in estr.upper():
                self._next_allowed[phone] = (
                    datetime.now() + timedelta(hours=24))
                try:
                    fwm = getattr(self._m, 'floodwait_mgr', None)
                    if fwm is not None:
                        await fwm.block(phone, 86400)
                except Exception:
                    pass
                self.stats['flood_events'] += 1
                await self._notify_team_flood(
                    phone, 86400, "PeerFlood أثناء الصور — 24 ساعة كاملة")
            elif 'UserPrivacyRestricted' in ename or 'privacy' in estr.lower():
                logger.info(f"[AUTOREPLY] proof album privacy restricted uid={sid}")
            else:
                logger.warning(
                    f"[AUTOREPLY] proof album failed via {phone}: "
                    f"{ename}: {estr}")
            self.stats['proof_errors'] += 1
            return False
        finally:
            if reserved:
                self._proof_inflight.discard(sid)

    async def greet(self, sender_id: int, sender_display: str,
                    username: str, chat_id: int, msg_id: int,
                    raw_text: str, source_phone: str = '') -> bool:
        """يرد كل حساب متاح بالتوازي بنص مختلف ومناسب للطلب.

        النجاح يعني وصول رد واحد على الأقل. تكرار الطلب أو فشل حساب لا
        يوقف بقية الحسابات، وأي استثناء غير قاتل لمسار نشر الطلب.
        """
        request_key = (int(chat_id or 0), int(msg_id or 0))
        request_reserved = False
        eligible: List[Dict] = []
        dispatch_started = False
        sid = 0
        try:
            if not self.enabled:
                self.stats['skip_disabled'] += 1
                return False
            sid = int(sender_id or 0)
            if sid <= 0:
                return False  # مرسل مجهول/قناة — لا وجهة

            # لا يوجد await بين فحص الطلب وحجزه: التنبيه الأصلي وإعادة
            # المحاولة بعد FloodWait لا يستطيعان بدء إرسالين للطلب نفسه.
            now_mono = time.monotonic()
            self._prune_request_done(now_mono)
            if (request_key in self._request_inflight or
                    request_key in self._request_done):
                self.stats['skip_dedup'] += 1
                return False
            self._request_inflight.add(request_key)
            request_reserved = True

            self._prune_contacted()
            self._rollover_day_if_needed()
            accounts = await self._autoreply_accounts()
            if not accounts:
                self.stats['skip_no_accounts'] += 1
                logger.info(
                    "[AUTOREPLY] no connected autoreply accounts — skipping "
                    f"uid={sid} (manual 🔴 button remains)")
                await self._remind_owner_no_accounts()
                return False

            # فحص قيود DB لكل الحسابات بالتوازي بدل انتظارها واحدًا واحدًا.
            flood_checks = await asyncio.gather(
                *(self._floodwait_blocked(str(a['phone'])) for a in accounts),
                return_exceptions=True)

            eligible = []
            contact_skips = 0
            account_skips = 0
            now = datetime.now()
            cooldown = timedelta(hours=self.contact_cooldown_h)
            # مقطع الحجز متزامن بالكامل: بعد كل await نعيد فحص التوفر،
            # ثم نحجز الحساب والعميل قبل أن يعمل أي task آخر.
            for acc, blocked in zip(accounts, flood_checks):
                phone = str(acc.get('phone') or '')
                contact_key = (sid, phone)
                if blocked is True:
                    account_skips += 1
                    continue
                last = self._contacted.get(contact_key)
                if (contact_key in self._contact_inflight or
                        (last and now - last < cooldown)):
                    contact_skips += 1
                    continue
                if (phone in self._account_inflight or
                        not self._account_available(phone, now)):
                    account_skips += 1
                    continue
                self._account_inflight.add(phone)
                self._contact_inflight.add(contact_key)
                eligible.append(acc)

            if not eligible:
                if contact_skips and not account_skips:
                    self.stats['skip_dedup'] += 1
                else:
                    self.stats['skip_cap'] += 1
                return False

            texts = self.greeting_plan(raw_text, len(eligible))
            if len(texts) != len(eligible) or len(set(texts)) != len(texts):
                # حارس دفاعي: لا إرسال أصلًا إذا لم تضمن الخطة نصًا فريدًا
                # لكل حساب. يحرر كل الحجوزات ولا يترك الحسابات معلقة.
                for acc in eligible:
                    phone = str(acc['phone'])
                    self._account_inflight.discard(phone)
                    self._contact_inflight.discard((sid, phone))
                self.stats['send_errors'] += 1
                logger.error("[AUTOREPLY] greeting plan was not unique — aborted")
                return False

            dispatch_started = True
            results = await asyncio.gather(
                *(self._send_greeting(
                    acc, text, sid, str(username or ''), int(chat_id or 0),
                    int(msg_id or 0), str(source_phone or ''))
                  for acc, text in zip(eligible, texts)),
                return_exceptions=True)
            sent = sum(1 for result in results if result is True)
            if sent:
                # لا نرسل صورًا إذا فشلت كل الرسائل النصية. أول حساب ناجح
                # فقط يرسل الألبوم؛ بقية الحسابات تحتفظ بردودها النصية.
                proof_acc = next(
                    acc for acc, result in zip(eligible, results) if result is True)
                await self._send_proof_album(
                    proof_acc, sid, str(username or ''), str(source_phone or ''))
            logger.info(
                f"[AUTOREPLY] request done chat={chat_id} msg={msg_id}: "
                f"{sent}/{len(eligible)} greetings sent")
            return sent > 0
        except Exception as e:
            logger.warning(f"[AUTOREPLY] greet error (non-fatal): {e}")
            return False
        finally:
            if eligible and not dispatch_started:
                # أي خلل أثناء تجهيز الخطة يسبق الإرسال؛ حرر كل ما حجزته
                # هذه الدعوة حتى لا تتعطل الحسابات في الطلبات التالية.
                for acc in eligible:
                    phone = str(acc.get('phone') or '')
                    self._account_inflight.discard(phone)
                    self._contact_inflight.discard((sid, phone))
            if request_reserved:
                self._request_inflight.discard(request_key)
                # رسالة المجموعة معرفها ثابت؛ TTL يمنع نمو الذاكرة بلا حد.
                self._request_done[request_key] = time.monotonic()

    # ------------------------------------------------------------------
    # [AUTOREPLY-READY v4.5.16] تذكير المُشغّل بغياب حسابات الرد
    #
    # حين تصل طلبات جديدة ولا يوجد أي حساب رد متصل، يظل النظام صامتًا
    # في السجلات فقط (skip_no_accounts) — المُشغّل لا يقرأ السجلات.
    # هذا التذكير يصل خاص المالك مرة كل AUTOREPLY_NOACC_REMIND_H ساعة
    # (افتراضي 6، و 0 = تعطيل) بخطوات الإضافة الحرفية. غير قاتل.
    # ------------------------------------------------------------------

    async def _remind_owner_no_accounts(self):
        try:
            hours = max(0, _env_int('AUTOREPLY_NOACC_REMIND_H', 6))
            if hours <= 0:
                return
            now = datetime.now()
            last = self._noacc_last_remind
            if last and (now - last) < timedelta(hours=hours):
                return
            self._noacc_last_remind = now
            _m = self._m
            _bc = getattr(_m, 'bot_client', None)
            oid = getattr(getattr(_m, 'config', None), 'owner_id', None)
            if (not _bc or not _bc.is_connected() or not oid):
                return
            await _bc.send_message(
                int(oid),
                "⚠️ الرد التلقائي متوقف — لا يوجد حساب رد متصل\n\n"
                "وصلت طلبات جديدة الآن ولا يوجد حساب يرسل التحية الأولى "
                "(زر 🔴 التواصل اليدوي يبقى شغالًا في قناة الطلبات).\n\n"
                "➕ إضافة حساب رد (مرة واحدة لكل حساب):\n"
                "1. أرسل /login للبوت\n"
                "2. اختر «💬 حساب رد تلقائي (Auto-Reply)»\n"
                "3. أرسل رقم الحساب بالصيغة الدولية (+966...)\n"
                "4. أرسل كود تيليجرام الذي يصله الحساب\n\n"
                "بعد الاتصال يبدأ الرد فورًا — رد أولي من كل حساب متاح "
                "بنص مختلف خلال ثوانٍ، وحدود الأمان: 25 رسالة/يوم للحساب، "
                "فاصل ≥ 4 دقائق، وتبريد العميل 24 ساعة لكل حساب.\n\n"
                "هذا التذكير مرة كل 6 ساعات فقط.",
                link_preview=False)
            logger.info(
                "[AUTOREPLY] owner reminded: no autoreply accounts "
                f"connected (next remind ≥ {hours}h)")
        except Exception as e:
            logger.debug(f"[AUTOREPLY] no-acc remind failed: {e}")

    # ------------------------------------------------------------------
    # [FLOOD-SAFE v4.5] تنبيه فوري للفريق في قناة الطلبات عند تقييد حساب
    # ------------------------------------------------------------------
    async def _notify_team_flood(self, phone: str, wait_s: int, kind: str):
        try:
            _m = self._m
            _bc = getattr(_m, 'bot_client', None)
            target = getattr(_m, 'requests_target_channel', 0)
            if (not _bc or not _bc.is_connected() or not target):
                return
            _until = datetime.now() + timedelta(seconds=wait_s)
            await _bc.send_message(
                target,
                "⚠️ <b>حساب رد تلقائي مقيّد مؤقتًا</b>\n"
                f"📱 الرقم: <code>{_htmlmod.escape(str(phone))}</code>\n"
                f"⏳ السبب: <b>{_htmlmod.escape(kind)}</b>\n"
                f"🕒 متاح مجددًا تلقائيًا ~ {_until.strftime('%H:%M')}\n\n"
                "🛡️ أُوقف الحساب كليًا حتى نهاية المدة — لن تُرسل منه أي "
                "رسائل ولن تُعاد المحاولة. طلبات جديدة ستُرَدّ من حساب "
                "رد آخر متاح، وزر 🔴 المحادثة يبقى للفريق.",
                parse_mode='html', link_preview=False)
        except Exception as e:
            logger.debug(f"[AUTOREPLY] flood notify failed: {e}")

    # ------------------------------------------------------------------
    # تقرير الحالة — /autoreply_status
    # ------------------------------------------------------------------

    async def status_report(self) -> str:
        self._rollover_day_if_needed()
        lines = ["💬 حسابات الرد التلقائي (Auto-Reply)", ""]
        try:
            accounts = await self._m.db.get_watchers_by_role('autoreply')
        except Exception:
            accounts = []
        clients = getattr(self._m, 'user_clients', None) or {}
        if not accounts:
            lines.append("ℹ️ لا توجد حسابات رد تلقائي مسجلة.")
            lines.append("➕ أضفها: اكتب Bot ← 🔐 تسجيل الدخول ← 💬 حساب رد تلقائي")
        else:
            lines.append(f"👥 المسجلة: {len(accounts)}")
            for acc in accounts:
                p = str(acc.get('phone') or '?')
                c = clients.get(p)
                connected = False
                try:
                    connected = bool(c is not None and c.is_connected())
                except Exception:
                    pass
                sent = self._sent_today.get(p, 0)
                nxt = self._next_allowed.get(p)
                wait = ''
                if nxt and datetime.now() < nxt:
                    wait = f" ⏳ ينتظر {int((nxt - datetime.now()).total_seconds())}ث"
                lines.append(
                    f"  • {p}: {'🟢 متصل' if connected else '🔴 غير متصل'} | "
                    f"اليوم {sent}/{self.daily_cap}{wait}")
        s = self.stats
        lines += [
            "",
            f"📨 مرسل اليوم (كل الحسابات): {sum(self._sent_today.values())}",
            f"📊 الإجمالي منذ الإقلاع: {s['sent_total']}",
            f"⏭️ تخطي: تكرار {s['skip_dedup']} | بلا حسابات {s['skip_no_accounts']} "
            f"| سقف {s['skip_cap']} | كيان {s['skip_entity']} "
            f"| خصوصية {s['skip_privacy']}",
            f"⚠️ فيض (احترمناه): {s['flood_events']} | أخطاء إرسال: {s['send_errors']}",
            f"🖼️ ألبومات الإثبات: {s['proof_sent']} | منع تكرار {s['proof_skip_dedup']} "
            f"| أخطاء غير قاتلة {s['proof_errors']}",
            f"⚙️ enabled={self.enabled} | سقف/يوم={self.daily_cap} | "
            f"فاصل≥{self.min_interval_s}ث | تبريد العميل={self.contact_cooldown_h}س",
            "",
            "🎯 كل حساب متاح يرد أوليًا بنص مختلف مناسب للطلب، ثم يكمل الفريق البشري",
        ]
        return "\n".join(lines)
