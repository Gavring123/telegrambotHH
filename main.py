import logging
import sqlite3
import aiohttp
import json
import asyncio
import os
import tempfile
from datetime import datetime
from dotenv import load_dotenv
from aiogram import Bot, Dispatcher, types
from aiogram.filters import Command
from aiogram.types import Message, ReplyKeyboardMarkup, KeyboardButton, ReplyKeyboardRemove
from aiogram.enums import ParseMode
from aiogram.client.default import DefaultBotProperties
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.context import FSMContext
import io
from openpyxl import Workbook
from openpyxl.styles import Font

# Настройка логирования
load_dotenv()
BOT_TOKEN = os.getenv("BOT_TOKEN")
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Инициализация бота и диспетчера
bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher()

# Определение состояний для конечного автомата
class ProfileStates(StatesGroup):
    waiting_for_profession = State()
    waiting_for_skills = State()
    waiting_for_area = State()
    waiting_for_experience = State()
    waiting_for_salary = State()
    waiting_for_work_format = State()

# Настройка базы данных
def setup_database():
    conn = sqlite3.connect('bot.db')
    cursor = conn.cursor()
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS users (
        user_id INTEGER PRIMARY KEY,
        name TEXT,
        profession TEXT,
        skills TEXT,
        area_id INTEGER,
        area_name TEXT,
        experience TEXT,
        salary INTEGER,
        work_format TEXT,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
        updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
    )
    ''')
    cursor.execute('''
    CREATE TABLE IF NOT EXISTS vacancies (
        hh_id TEXT PRIMARY KEY,
        title TEXT,
        company TEXT,
        salary_from INTEGER,
        salary_to INTEGER,
        experience TEXT,
        description TEXT,
        skills TEXT,
        work_format TEXT,
        url TEXT,
        score REAL,
        match_details TEXT,
        ai_analysis TEXT,
        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
    )
    ''')
    conn.commit()
    conn.close()
    logger.info("База данных настроена")

# Получение профиля пользователя из базы данных
def get_user_profile(user_id):
    conn = sqlite3.connect('bot.db')
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
    row = cursor.fetchone()
    conn.close()
    if row:
        skills = row[3].split(',') if row[3] else []
        return {
            'user_id': row[0],
            'name': row[1],
            'profession': row[2],
            'skills': skills,
            'area_id': row[4] if len(row) > 4 else 1,
            'area_name': row[5] if len(row) > 5 else "Москва",
            'experience': row[6] if len(row) > 6 else "between1And3",
            'salary': row[7] if len(row) > 7 else 100000,
            'work_format': row[8] if len(row) > 8 else "any"
        }
    return None

# Сохранение профиля пользователя в базу данных
def save_user_profile(user_id, name, profession, skills, area_id, area_name, experience, salary, work_format):
    conn = sqlite3.connect('bot.db')
    cursor = conn.cursor()
    cursor.execute('''
    INSERT OR REPLACE INTO users (user_id, name, profession, skills, area_id, area_name, experience, salary, work_format, updated_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (user_id, name, profession, ','.join(skills), area_id, area_name, experience, salary, work_format, datetime.now()))
    conn.commit()
    conn.close()
    logger.info(f"Профиль сохранен для {user_id}")

# Проверка существования вакансии в базе данных
def check_vacancy_exists(hh_id):
    conn = sqlite3.connect('bot.db')
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM vacancies WHERE hh_id = ?", (hh_id,))
    count = cursor.fetchone()[0]
    conn.close()
    return count > 0

# Сохранение вакансии в базу данных
def save_vacancy(vacancy, score, match_details, ai_analysis=""):
    conn = sqlite3.connect('bot.db')
    cursor = conn.cursor()
    vacancy_skills = [skill['name'] for skill in vacancy.get('key_skills', [])]
    work_format = "office"
    if vacancy.get('schedule', {}).get('id') == 'remote':
        work_format = "remote"
    url = vacancy.get('alternate_url', f"https://hh.ru/vacancy/{vacancy['id']}")
    cursor.execute('''
    INSERT OR REPLACE INTO vacancies 
    (hh_id, title, company, salary_from, salary_to, experience, description, skills, work_format, url, score, match_details, ai_analysis)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (
        vacancy['id'],
        vacancy['name'],
        vacancy['employer']['name'] if vacancy.get('employer') else 'Не указано',
        vacancy['salary']['from'] if vacancy.get('salary') else None,
        vacancy['salary']['to'] if vacancy.get('salary') else None,
        vacancy['experience']['name'] if vacancy.get('experience') else 'Не указано',
        vacancy['description'][:1000] if vacancy.get('description') else 'Описание отсутствует',
        ','.join(vacancy_skills),
        work_format,
        url,
        score,
        json.dumps(match_details, ensure_ascii=False),
        ai_analysis
    ))
    conn.commit()
    conn.close()
    logger.info(f"Вакансия {vacancy['id']} сохранена с оценкой {score}")

# Запрос к локальной ИИ-модели (LM Studio)
async def query_lm_studio(prompt: str, system_message: str = "") -> str:
    try:
        url = "http://localhost:1234/v1/chat/completions"
        headers = {"Content-Type": "application/json"}
        messages = [{"role": "user", "content": prompt}] if not system_message else [
            {"role": "system", "content": system_message}, {"role": "user", "content": prompt}]
        data = {"model": "local-model", "messages": messages, "temperature": 0.3, "max_tokens": 2000}
        async with aiohttp.ClientSession() as session:
            async with session.post(url, headers=headers, json=data) as response:
                if response.status == 200:
                    result = await response.json()
                    return result["choices"][0]["message"]["content"]
                else:
                    logger.error(f"Ошибка LM Studio: {response.status}")
                    return "Анализ не доступен"
    except Exception as e:
        logger.error(f"Ошибка подключения к LM Studio: {e}")
        return "Анализ не доступен"

# Анализ вакансии с помощью ИИ
async def analyze_vacancy_with_ai(vacancy_description, user_skills, user_experience, vacancy_title):
    prompt = f"Извлеки ключевые навыки из описания вакансии '{vacancy_title}'. Сравни их с навыками пользователя: {', '.join(user_skills)}. Опыт: {user_experience}. Верни JSON с полями: extracted_skills, matching_skills, missing_skills, recommendations."
    system_message = "Ты HR-эксперт. Отвечай только в формате JSON без лишнего текста."
    analysis_text = await query_lm_studio(prompt, system_message)
    logger.info(f"Ответ от LM Studio: {analysis_text}")
    if "Анализ не доступен" in analysis_text:
        return {"extracted_skills": [], "matching_skills": [], "missing_skills": [], "recommendations": ["Анализ не доступен"]}
    try:
        analysis_text = analysis_text.strip()
        return json.loads(analysis_text)
    except json.JSONDecodeError as e:
        logger.error(f"Ошибка декодирования JSON: {e}, текст: {analysis_text}")
        return {"extracted_skills": [], "matching_skills": [], "missing_skills": [], "recommendations": ["Ошибка разбора JSON"]}

# Расчет оценки вакансии
def calculate_vacancy_score(vacancy, user_profile, ai_analysis):
    score = 0
    match_details = {}
    weights = {"skills": 0.4, "experience": 0.3, "salary": 0.2, "location": 0.1}
    max_score = 100
    matching = len(ai_analysis.get("matching_skills", []))
    total = matching + len(ai_analysis.get("missing_skills", []))
    logger.info(f"Matching: {matching}, Total: {total}, AI Analysis: {ai_analysis}")
    skills_score = (matching / total * weights["skills"] * max_score) if total > 0 else 0
    score += skills_score
    match_details["skills_score"] = skills_score
    return round(score, 2), match_details

# Получение вакансий из HeadHunter API
async def get_vacancies_from_hh(profession, area_id, experience, salary=None, schedule=None):
    params = {'text': profession, 'area': area_id, 'experience': experience, 'per_page': 20}
    if salary and salary > 0:
        params['salary'] = salary
    if schedule and schedule != 'any':
        params['schedule'] = schedule
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get('https://api.hh.ru/vacancies', params=params) as response:
                logger.info(f"Запрос к HH API: {params}")
                if response.status == 200:
                    data = await response.json()
                    return data.get('items', [])
                else:
                    logger.error(f"Ошибка HH API: {response.status}")
                    return []
    except Exception as e:
        logger.error(f"Ошибка при запросе к HH API: {e}")
        return []

# Получение area_id из HeadHunter API
async def get_area_id(area_name: str) -> tuple:
    """Получает area_id и имя региона из HeadHunter API по названию региона."""
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get('https://api.hh.ru/areas') as response:
                if response.status == 200:
                    areas = await response.json()
                    for area in areas:
                        if area['name'].lower() == area_name.lower():
                            return area['id'], area['name']
                        for sub_area in area.get('areas', []):
                            if sub_area['name'].lower() == area_name.lower():
                                return sub_area['id'], sub_area['name']
                            for sub_sub_area in sub_area.get('areas', []):
                                if sub_sub_area['name'].lower() == area_name.lower():
                                    return sub_sub_area['id'], sub_sub_area['name']
        logger.warning(f"Регион {area_name} не найден, используется Москва (area_id=1)")
        return 1, "Москва"
    except Exception as e:
        logger.error(f"Ошибка при запросе регионов: {e}")
        return 1, "Москва"

# Клавиатура для выбора опыта
def get_experience_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Нет опыта")],
            [KeyboardButton(text="От 1 года до 3 лет")],
            [KeyboardButton(text="От 3 до 6 лет")],
            [KeyboardButton(text="Более 6 лет")]
        ],
        resize_keyboard=True
    )

# Клавиатура для выбора формата работы
def get_work_format_keyboard():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Удалённая работа")],
            [KeyboardButton(text="Офис")],
            [KeyboardButton(text="Гибридный формат")],
            [KeyboardButton(text="Любой формат")]
        ],
        resize_keyboard=True
    )

# Создание Excel-отчета
async def create_excel_report(vacancies_data):
    wb = Workbook()
    ws = wb.active
    ws.title = "Анализ вакансий"
    headers = ["Название", "Компания", "ЗП от", "ЗП до", "Ссылка", "Оценка"]
    for col, header in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col, value=header)
        cell.font = Font(bold=True)
    for row, vacancy in enumerate(vacancies_data, 2):
        ws.cell(row=row, column=1, value=vacancy.get('title', ''))
        ws.cell(row=row, column=2, value=vacancy.get('company', ''))
        ws.cell(row=row, column=3, value=vacancy.get('salary_from', ''))
        ws.cell(row=row, column=4, value=vacancy.get('salary_to', ''))
        ws.cell(row=row, column=5, value=vacancy.get('url', ''))
        ws.cell(row=row, column=6, value=vacancy.get('score', 0))
        logger.info(f"Запись в Excel: {vacancy}")
    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    return buffer

# Обработчик команды /start
@dp.message(Command("start"))
async def cmd_start(message: Message, state: FSMContext):
    user = message.from_user
    profile = get_user_profile(user.id)
    if profile:
        await message.answer(f"С возвращением, {user.first_name}! Используйте /analyze для анализа.")
        return
    await message.answer(f"Привет, {user.first_name}! Введите профессию:")
    await state.set_state(ProfileStates.waiting_for_profession)

# Обработчик команды /edit_profile
@dp.message(Command("edit_profile"))
async def cmd_edit_profile(message: Message, state: FSMContext):
    user = message.from_user
    profile = get_user_profile(user.id)
    if not profile:
        await message.answer("Сначала создайте профиль с помощью /start")
        return
    await message.answer(
        f"Текущий профиль:\n"
        f"Профессия: {profile['profession']}\n"
        f"Навыки: {', '.join(profile['skills'])}\n"
        f"Регион: {profile['area_name']}\n"
        f"Опыт: {profile['experience']}\n"
        f"Зарплата: {profile['salary']}\n"
        f"Формат работы: {profile['work_format']}\n\n"
        "Введите новую профессию (или напишите 'пропустить', чтобы оставить текущую):"
    )
    await state.set_state(ProfileStates.waiting_for_profession)
    await state.update_data(editing=True, old_profile=profile)

# Обработчики состояний для создания/редактирования профиля
@dp.message(ProfileStates.waiting_for_profession)
async def process_profession(message: Message, state: FSMContext):
    data = await state.get_data()
    if data.get('editing') and message.text.strip().lower() == 'пропустить':
        profession = data['old_profile']['profession']
    else:
        profession = message.text.strip()
    await state.update_data(profession=profession)
    await message.answer("Введите новые навыки через запятую (или 'пропустить'):")
    await state.set_state(ProfileStates.waiting_for_skills)

@dp.message(ProfileStates.waiting_for_skills)
async def process_skills(message: Message, state: FSMContext):
    data = await state.get_data()
    if data.get('editing') and message.text.strip().lower() == 'пропустить':
        skills = data['old_profile']['skills']
    else:
        skills = [skill.strip() for skill in message.text.strip().split(',')]
    await state.update_data(skills=skills)
    await message.answer("Введите новый регион (или 'пропустить'):")
    await state.set_state(ProfileStates.waiting_for_area)

@dp.message(ProfileStates.waiting_for_area)
async def process_area(message: Message, state: FSMContext):
    data = await state.get_data()
    area_name = message.text.strip().lower()
    if data.get('editing') and area_name == 'пропустить':
        area_id = data['old_profile']['area_id']
        area_name = data['old_profile']['area_name']
    else:
        area_id, area_name = await get_area_id(area_name)
    await state.update_data(area_id=area_id, area_name=area_name)
    await message.answer("Выберите новый опыт (или 'пропустить'):", reply_markup=get_experience_keyboard())
    await state.set_state(ProfileStates.waiting_for_experience)

@dp.message(ProfileStates.waiting_for_experience)
async def process_experience(message: Message, state: FSMContext):
    data = await state.get_data()
    experience_map = {
        "Нет опыта": "noExperience",
        "От 1 года до 3 лет": "between1And3",
        "От 3 до 6 лет": "between3And6",
        "Более 6 лет": "moreThan6",
        "пропустить": data['old_profile']['experience'] if data.get('editing') else None
    }
    experience = experience_map.get(message.text.strip())
    if not experience:
        await message.answer("Выберите из списка или напишите 'пропустить':", reply_markup=get_experience_keyboard())
        return
    await state.update_data(experience=experience)
    await message.answer("Введите новую зарплату (или 'пропустить'):", reply_markup=ReplyKeyboardRemove())
    await state.set_state(ProfileStates.waiting_for_salary)

@dp.message(ProfileStates.waiting_for_salary)
async def process_salary(message: Message, state: FSMContext):
    data = await state.get_data()
    if data.get('editing') and message.text.strip().lower() == 'пропустить':
        salary = data['old_profile']['salary']
    elif not message.text.strip().isdigit():
        await message.answer("Введите число или 'пропустить':")
        return
    else:
        salary = int(message.text.strip())
    await state.update_data(salary=salary)
    await message.answer("Выберите новый формат работы (или 'пропустить'):", reply_markup=get_work_format_keyboard())
    await state.set_state(ProfileStates.waiting_for_work_format)

@dp.message(ProfileStates.waiting_for_work_format)
async def process_work_format(message: Message, state: FSMContext):
    data = await state.get_data()
    work_format_map = {
        "Удалённая работа": "remote",
        "Офис": "office",
        "Гибридный формат": "flexible",
        "Любой формат": "any",
        "пропустить": data['old_profile']['work_format'] if data.get('editing') else None
    }
    work_format = work_format_map.get(message.text.strip())
    if not work_format:
        await message.answer("Выберите из списка или напишите 'пропустить':", reply_markup=get_work_format_keyboard())
        return
    data = await state.get_data()
    save_user_profile(
        message.from_user.id,
        message.from_user.first_name,
        data['profession'],
        data['skills'],
        data['area_id'],
        data['area_name'],
        data['experience'],
        data['salary'],
        work_format
    )
    await state.clear()
    await message.answer("Профиль обновлен! Запускаю анализ вакансий...", reply_markup=ReplyKeyboardRemove())
    await cmd_analyze(message)

# Обработчик команды /analyze
@dp.message(Command("analyze"))
async def cmd_analyze(message: Message):
    user = message.from_user
    profile = get_user_profile(user.id)
    if not profile:
        await message.answer("Настройте профиль с /start")
        return
    await message.answer("Ищу вакансии...")
    schedule = profile['work_format'] if profile['work_format'] != 'any' else None
    vacancies = await get_vacancies_from_hh(profile['profession'], profile['area_id'], profile['experience'], profile['salary'], schedule)
    if not vacancies:
        await message.answer(
            "Вакансий не найдено. Попробуйте:\n"
            "- Изменить регион\n"
            "- Снизить ожидаемую зарплату\n"
            "- Изменить формат работы на 'Любой'\n"
            "Используйте /edit_profile для изменения профиля."
        )
        return
    analyzed_vacancies = []
    for vacancy in vacancies:
        if not check_vacancy_exists(vacancy['id']):
            ai_analysis = await analyze_vacancy_with_ai(vacancy.get('description', ''), profile['skills'], profile['experience'], vacancy['name'])
            score, match_details = calculate_vacancy_score(vacancy, profile, ai_analysis)
            save_vacancy(vacancy, score, match_details, json.dumps(ai_analysis))
            analyzed_vacancies.append({
                'title': vacancy['name'],
                'company': vacancy['employer']['name'] if vacancy.get('employer') else 'Не указано',
                'salary_from': vacancy['salary']['from'] if vacancy.get('salary') else None,
                'salary_to': vacancy['salary']['to'] if vacancy.get('salary') else None,
                'url': vacancy.get('alternate_url', f"https://hh.ru/vacancy/{vacancy['id']}"),
                'score': score
            })
            logger.info(f"Анализ вакансии {vacancy['id']}: Score={score}, AI Analysis={ai_analysis}")
    if not analyzed_vacancies:
        await message.answer(
            "Подходящих вакансий не найдено. Попробуйте:\n"
            "- Изменить регион\n"
            "- Снизить зарплату\n"
            "- Изменить формат работы\n"
            "Используйте /edit_profile."
        )
        return
    await message.answer("Формирую отчет...")
    excel_buffer = await create_excel_report(analyzed_vacancies)
    if excel_buffer:
        with tempfile.NamedTemporaryFile(suffix='.xlsx', delete=False) as tmp_file:
            tmp_file.write(excel_buffer.getvalue())
            tmp_file_path = tmp_file.name
        with open(tmp_file_path, 'rb') as file:
            await message.answer_document(types.BufferedInputFile(file.read(), filename="vacancies_report.xlsx"))
        os.unlink(tmp_file_path)
        await message.answer("Отчет отправлен!")
    else:
        await message.answer("Ошибка при создании отчета.")

# Основная функция запуска бота
async def main():
    setup_database()
    await dp.start_polling(bot)

if __name__ == '__main__':
    asyncio.run(main())