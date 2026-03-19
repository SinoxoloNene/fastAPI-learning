from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
app = FastAPI()

# @app.get("/")
# def root():
#     return {"Hello":"World"}

# users =[]

# class User(BaseModel):
#     id: int
#     name: str
#     email: str


# @app.get("/users")
# def get_users():
#     return users
    
# @app.get("/users/{user_id}")
# def get_user(user_id: int):
#     for user in users:
#         if user.id == user_id:
#             return user
#     raise HTTPException(status_code=404, detail="User not found")

# @app.post("/users")
# def create_user(user: User):
#     users.append(user)
#     return user
    
# @app.put("/users/{user_id}")
# def update_user(user_id: int, updated_user: User):
#     for index, user in enumerate(users):
#         if user.id == user_id:
#             users[index] = updated_user
#             return updated_user
#     raise HTTPException(status_code=404, detail="User not found")

# @app.delete("/users/{user_id}")
# def delete_user(user_id: int):
#     for index, user in enumerate(users):
#         if user.id == user_id:
#             users.pop(index)
#             return {"message": "User deleted"}
#     raise HTTPException(status_code=404, detail="User not found")