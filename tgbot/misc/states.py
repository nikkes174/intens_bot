from aiogram.fsm.state import State, StatesGroup


class City(StatesGroup):
    choice = State()

class Toy(StatesGroup):
    choice = State()


class AdminLessonStates(StatesGroup):
    waiting_materials = State()


class AdminIntroStates(StatesGroup):
    waiting_video = State()
