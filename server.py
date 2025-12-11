# server.py
from fastapi import FastAPI, File, UploadFile, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
import socketio
import os
from pathlib import Path
import time
from threading import Thread

UPLOAD_DIR = Path("uploads")
UPLOAD_DIR.mkdir(exist_ok=True)

# Create FastAPI app
app = FastAPI()

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Create SocketIO server
sio = socketio.AsyncServer(cors_allowed_origins="*", async_mode='asgi')
socketio_app = socketio.ASGIApp(sio, app)

# Room-based system
ROOMS = {}  # room_name -> {"creator": username, "users": {username: sid}}
USER_TO_ROOM = {}  # username -> room_name
SID_TO_USER = {}  # sid -> username
MAX_USERS_PER_ROOM = 5
ROOM_CALL_STATE = {}  # room_name -> {"in_call": True/False, "caller": username, "to": username or "room", "started_at": timestamp, "answered": False, "accepted_by": [list of usernames], "rejected_by": [list of usernames]}
CALL_TIMEOUT = 60  # 1 minute in seconds

@app.get("/")
async def index():
    return FileResponse("client.html")

@app.post("/upload/audio")
async def upload_audio(audio: UploadFile = File(...)):
    if not audio:
        raise HTTPException(status_code=400, detail="no file")
    
    # Secure filename
    filename = audio.filename
    if not filename:
        raise HTTPException(status_code=400, detail="no filename")
    
    # Sanitize filename
    filename = "".join(c for c in filename if c.isalnum() or c in "._-")
    filename = f"{os.urandom(6).hex()}_{filename}"
    dest = UPLOAD_DIR / filename
    
    # Save file
    with open(dest, "wb") as f:
        content = await audio.read()
        f.write(content)
    
    return JSONResponse({"url": f"/uploads/{filename}"})

@app.get("/uploads/{filename:path}")
async def serve_upload(filename: str):
    # Determine MIME type based on file extension for proper audio playback
    mime_types = {
        '.webm': 'audio/webm',
        '.mp4': 'audio/mp4',
        '.m4a': 'audio/mp4',
        '.aac': 'audio/aac',
        '.mp3': 'audio/mpeg',
        '.ogg': 'audio/ogg',
        '.wav': 'audio/wav',
        '.opus': 'audio/opus'
    }
    
    file_path = UPLOAD_DIR / filename
    if not file_path.exists():
        raise HTTPException(status_code=404, detail="File not found")
    
    file_ext = Path(filename).suffix.lower()
    media_type = mime_types.get(file_ext, 'audio/webm')  # Default to webm
    
    return FileResponse(
        path=file_path,
        media_type=media_type,
        filename=filename
    )

@sio.event
async def connect(sid, environ):
    print("Client connected", sid)
    await sio.emit("connected", {"sid": sid}, room=sid)

@sio.event
async def disconnect(sid):
    username = SID_TO_USER.get(sid)
    
    if not username:
        return
    
    room_name = USER_TO_ROOM.get(username)
    if not room_name or room_name not in ROOMS:
        # Clean up orphaned data
        if username in USER_TO_ROOM:
            del USER_TO_ROOM[username]
        if sid in SID_TO_USER:
            del SID_TO_USER[sid]
        return
    
    room = ROOMS[room_name]
    is_creator = room["creator"] == username
    
    print(f"User {username} disconnected from room '{room_name}' (creator: {is_creator})")
    
    if is_creator:
        # Remove all users and delete room
        members = list(room["users"].keys())
        for member in members:
            if member in USER_TO_ROOM:
                del USER_TO_ROOM[member]
            member_sid = room["users"][member]
            if member_sid in SID_TO_USER:
                del SID_TO_USER[member_sid]
            # Notify each user
            await sio.emit("room_deleted", {"msg": "Room creator left. Room has been deleted."}, room=member_sid)
        
        del ROOMS[room_name]
        # Clear call state if exists
        if room_name in ROOM_CALL_STATE:
            del ROOM_CALL_STATE[room_name]
        print(f"Room '{room_name}' deleted (creator left)")
    else:
        # If user disconnecting was in a call, end the call
        if room_name in ROOM_CALL_STATE and ROOM_CALL_STATE[room_name]["in_call"]:
            if ROOM_CALL_STATE[room_name]["caller"] == username:
                # Caller disconnected, end call for everyone
                ROOM_CALL_STATE[room_name] = {"in_call": False, "caller": None}
                await sio.emit("call_ended", {"msg": "Call ended - caller disconnected"}, room=room_name)
        
        # Remove only this user
        del room["users"][username]
        del USER_TO_ROOM[username]
        del SID_TO_USER[sid]
        
        # Notify remaining users
        members = list(room["users"].keys())
        await sio.emit("user_left", {
            "username": username,
            "members": members
        }, room=room_name)

@sio.event
async def create_room(sid, data):
    room_name = data.get("room_name", "").strip()
    username = data.get("username", "").strip()
    
    if not room_name or not username:
        await sio.emit("error", {"msg": "Room name and username required"}, room=sid)
        return
    
    # Check if user is already in a room
    if username in USER_TO_ROOM:
        await sio.emit("error", {"msg": "You are already in a room. Leave your current room first."}, room=sid)
        return
    
    # Check if room already exists
    if room_name in ROOMS:
        await sio.emit("error", {"msg": "Room name already exists. Please choose a different name."}, room=sid)
        return
    
    # Create room
    ROOMS[room_name] = {
        "creator": username,
        "users": {username: sid}
    }
    USER_TO_ROOM[username] = room_name
    SID_TO_USER[sid] = username
    
    # Join socket room
    await sio.enter_room(sid, room_name)
    
    await sio.emit("room_created", {
        "room_name": room_name,
        "username": username,
        "members": [username]
    }, room=sid)
    
    print(f"Room '{room_name}' created by {username}")

@sio.event
async def join_room(sid, data):
    room_name = data.get("room_name", "").strip()
    username = data.get("username", "").strip()
    
    if not room_name or not username:
        await sio.emit("error", {"msg": "Room name and username required"}, room=sid)
        return
    
    # Check if user is already in a room
    if username in USER_TO_ROOM:
        await sio.emit("error", {"msg": "You are already in a room. Leave your current room first."}, room=sid)
        return
    
    # Check if room exists
    if room_name not in ROOMS:
        await sio.emit("error", {"msg": "Room does not exist"}, room=sid)
        return
    
    room = ROOMS[room_name]
    
    # Check if room is full
    if len(room["users"]) >= MAX_USERS_PER_ROOM:
        await sio.emit("error", {"msg": f"Room is full (max {MAX_USERS_PER_ROOM} users)"}, room=sid)
        return
    
    # Check if username already exists in room
    if username in room["users"]:
        await sio.emit("error", {"msg": "Username already taken in this room. Please choose a different name."}, room=sid)
        return
    
    # Add user to room
    room["users"][username] = sid
    USER_TO_ROOM[username] = room_name
    SID_TO_USER[sid] = username
    
    # Join socket room
    await sio.enter_room(sid, room_name)
    
    # Notify all users in room about new member
    members = list(room["users"].keys())
    await sio.emit("room_joined", {
        "room_name": room_name,
        "username": username,
        "members": members
    }, room=room_name)
    
    print(f"{username} joined room '{room_name}'")

@sio.event
async def leave_room(sid):
    username = SID_TO_USER.get(sid)
    
    if not username:
        await sio.emit("error", {"msg": "You are not in any room"}, room=sid)
        return
    
    room_name = USER_TO_ROOM.get(username)
    if not room_name or room_name not in ROOMS:
        await sio.emit("error", {"msg": "Room not found"}, room=sid)
        return
    
    room = ROOMS[room_name]
    is_creator = room["creator"] == username
    
    # Leave socketio room
    await sio.leave_room(sid, room_name)
    
    if is_creator:
        # Remove all users and delete room
        members = list(room["users"].keys())
        for member in members:
            if member in USER_TO_ROOM:
                del USER_TO_ROOM[member]
            member_sid = room["users"][member]
            if member_sid in SID_TO_USER:
                del SID_TO_USER[member_sid]
            # Notify each user
            await sio.emit("room_deleted", {"msg": "Room creator left. Room has been deleted."}, room=member_sid)
        
        del ROOMS[room_name]
        # Clear call state if exists
        if room_name in ROOM_CALL_STATE:
            del ROOM_CALL_STATE[room_name]
        await sio.emit("left_room", {"msg": "You left the room and it has been deleted."}, room=sid)
    else:
        # If user leaving was in a call, end the call
        if room_name in ROOM_CALL_STATE and ROOM_CALL_STATE[room_name]["in_call"]:
            if ROOM_CALL_STATE[room_name]["caller"] == username:
                # Caller left, end call for everyone
                ROOM_CALL_STATE[room_name] = {"in_call": False, "caller": None}
                await sio.emit("call_ended", {"msg": "Call ended - caller left"}, room=room_name)
        
        # Remove only this user
        del room["users"][username]
        del USER_TO_ROOM[username]
        del SID_TO_USER[sid]
        
        # Notify remaining users
        members = list(room["users"].keys())
        await sio.emit("user_left", {
            "username": username,
            "members": members
        }, room=room_name)
        
        await sio.emit("left_room", {"msg": "You left the room."}, room=sid)

@sio.event
async def get_members(sid):
    username = SID_TO_USER.get(sid)
    
    if not username:
        await sio.emit("error", {"msg": "You are not in any room"}, room=sid)
        return
    
    room_name = USER_TO_ROOM.get(username)
    if not room_name or room_name not in ROOMS:
        await sio.emit("error", {"msg": "Room not found"}, room=sid)
        return
    
    room = ROOMS[room_name]
    await sio.emit("members_list", {"members": list(room["users"].keys())}, room=sid)

@sio.event
async def msg(sid, data):
    from_user = SID_TO_USER.get(sid)
    to = data.get("to")
    if to:
        to = str(to).strip()
    else:
        to = ""
    
    if not from_user:
        await sio.emit("error", {"msg": "You are not in any room"}, room=sid)
        return
    
    room_name = USER_TO_ROOM.get(from_user)
    if not room_name or room_name not in ROOMS:
        await sio.emit("error", {"msg": "Room not found"}, room=sid)
        return
    
    room = ROOMS[room_name]
    
    # Check if there are at least 2 users in the room
    if len(room["users"]) < 2:
        await sio.emit("error", {"msg": "At least 2 users must be in the room to send messages"}, room=sid)
        return
    
    data["from"] = from_user
    
    # If 'to' is specified, send to that specific user in the room
    if to:
        # Check if recipient is in the room
        if to not in room["users"]:
            await sio.emit("error", {"msg": f"User '{to}' not found in room"}, room=sid)
            return
        # Send to specific user
        await sio.emit("msg", data, room=room["users"][to])
        # Also send back to sender so they see their own messages
        await sio.emit("msg", data, room=sid)
    else:
        # Broadcast to all users in room
        await sio.emit("msg", data, room=room_name)

@sio.on("webrtc-offer")
async def webrtc_offer(sid, data):
    from_user = SID_TO_USER.get(sid)
    to = data.get("to")
    if to:
        to = str(to).strip()
    else:
        to = ""
    
    if not from_user:
        return
    
    room_name = USER_TO_ROOM.get(from_user)
    if not room_name or room_name not in ROOMS:
        return
    
    room = ROOMS[room_name]
    
    # Check if there are at least 2 users in the room
    if len(room["users"]) < 2:
        await sio.emit("error", {"msg": "At least 2 users must be in the room to make a call"}, room=sid)
        return
    
    # Check if room is already in a call
    if room_name in ROOM_CALL_STATE and ROOM_CALL_STATE[room_name]["in_call"]:
        caller = ROOM_CALL_STATE[room_name]["caller"]
        if caller != from_user:
            await sio.emit("error", {"msg": f"Room is already in a call with {caller}"}, room=sid)
            return
    
    # Mark room as in call with timestamp
    ROOM_CALL_STATE[room_name] = {
        "in_call": True, 
        "caller": from_user,
        "to": to,
        "started_at": time.time(),
        "answered": False,
        "accepted_by": [from_user],  # Caller is automatically in the call
        "rejected_by": []  # Track who rejected
    }
    
    data["from"] = from_user
    
    if to:
        # Send to specific user
        if to not in room["users"]:
            ROOM_CALL_STATE[room_name] = {"in_call": False, "caller": None}
            await sio.emit("error", {"msg": f"User '{to}' not found in room"}, room=sid)
            return
        await sio.emit("incoming_call", {"caller": from_user, "to": to, "sdp": data.get("sdp"), "isVideo": data.get("isVideo", False)}, room=room["users"][to])
        await sio.emit("call_ringing", {"caller": from_user, "to": to}, room=sid)
        # Notify room that a call started
        await sio.emit("call_started", {"caller": from_user, "to": to}, room=room_name)
        
        # Set timeout for specific user call
        async def timeout_call():
            await sio.sleep(CALL_TIMEOUT)
            if room_name in ROOM_CALL_STATE and ROOM_CALL_STATE[room_name]["in_call"]:
                if not ROOM_CALL_STATE[room_name].get("answered", False):
                    ROOM_CALL_STATE[room_name] = {"in_call": False, "caller": None}
                    await sio.emit("call_timeout", {"msg": "Call timed out - no answer"}, room=sid)
                    await sio.emit("call_ended", {"msg": "Call timed out"}, room=room["users"][to])
        
        # Note: We'll use threading for timeout since sio.sleep might not be available
        def timeout_call_sync():
            time.sleep(CALL_TIMEOUT)
            if room_name in ROOM_CALL_STATE and ROOM_CALL_STATE[room_name]["in_call"]:
                if not ROOM_CALL_STATE[room_name].get("answered", False):
                    ROOM_CALL_STATE[room_name] = {"in_call": False, "caller": None}
                    # Use asyncio to emit
                    import asyncio
                    loop = asyncio.new_event_loop()
                    asyncio.set_event_loop(loop)
                    loop.run_until_complete(sio.emit("call_timeout", {"msg": "Call timed out - no answer"}, room=sid))
                    loop.run_until_complete(sio.emit("call_ended", {"msg": "Call timed out"}, room=room["users"][to]))
                    loop.close()
        
        Thread(target=timeout_call_sync, daemon=True).start()
    else:
        # Broadcast to all users in room (except caller)
        for username, user_sid in room["users"].items():
            if username != from_user:
                await sio.emit("incoming_call", {"caller": from_user, "to": "room", "sdp": data.get("sdp"), "isVideo": data.get("isVideo", False)}, room=user_sid)
        await sio.emit("call_ringing", {"caller": from_user, "to": "room"}, room=sid)
        # Notify room that a call started
        await sio.emit("call_started", {"caller": from_user, "to": "room"}, room=room_name)
        
        # Set timeout for room call
        def timeout_room_call():
            time.sleep(CALL_TIMEOUT)
            if room_name in ROOM_CALL_STATE and ROOM_CALL_STATE[room_name]["in_call"]:
                accepted_by = ROOM_CALL_STATE[room_name].get("accepted_by", [])
                # If only caller is in accepted_by (no one else accepted), end the call
                if len(accepted_by) <= 1:
                    ROOM_CALL_STATE[room_name] = {"in_call": False, "caller": None}
                    import asyncio
                    loop = asyncio.new_event_loop()
                    asyncio.set_event_loop(loop)
                    loop.run_until_complete(sio.emit("call_timeout", {"msg": "Call timed out - no one answered"}, room=sid))
                    loop.run_until_complete(sio.emit("call_ended", {"msg": "Call timed out"}, room=room_name))
                    loop.close()
        
        Thread(target=timeout_room_call, daemon=True).start()

@sio.on("webrtc-answer")
async def webrtc_answer(sid, data):
    from_user = SID_TO_USER.get(sid)
    to = data.get("to")
    if to:
        to = str(to).strip()
    else:
        to = ""
    
    if not from_user:
        return
    
    room_name = USER_TO_ROOM.get(from_user)
    if not room_name or room_name not in ROOMS:
        return
    
    room = ROOMS[room_name]
    
    # Mark call as answered and track who accepted
    if room_name in ROOM_CALL_STATE and ROOM_CALL_STATE[room_name]["in_call"]:
        if "accepted_by" not in ROOM_CALL_STATE[room_name]:
            ROOM_CALL_STATE[room_name]["accepted_by"] = []
        if "rejected_by" not in ROOM_CALL_STATE[room_name]:
            ROOM_CALL_STATE[room_name]["rejected_by"] = []
        
        # Add user to accepted list if not already there
        if from_user not in ROOM_CALL_STATE[room_name]["accepted_by"]:
            ROOM_CALL_STATE[room_name]["accepted_by"].append(from_user)
        
        # Remove from rejected list if they were there (user changed their mind)
        if from_user in ROOM_CALL_STATE[room_name]["rejected_by"]:
            ROOM_CALL_STATE[room_name]["rejected_by"].remove(from_user)
        
        ROOM_CALL_STATE[room_name]["answered"] = True
    
    data["from"] = from_user
    
    if to:
        # Send answer to specific user (1-to-1 call)
        if to in room["users"]:
            await sio.emit("webrtc-answer", data, room=room["users"][to])
            await sio.emit("call_accepted", {"from": from_user}, room=room["users"][to])
    else:
        # Room call - send answer to caller and notify others
        if room_name in ROOM_CALL_STATE and ROOM_CALL_STATE[room_name]["in_call"]:
            caller = ROOM_CALL_STATE[room_name]["caller"]
            if caller in room["users"]:
                await sio.emit("webrtc-answer", data, room=room["users"][caller])
                await sio.emit("call_accepted", {"from": from_user, "is_room_call": True}, room=room["users"][caller])
            # Notify other room members that someone accepted (but they still need to accept)
            for username, user_sid in room["users"].items():
                if username != from_user and username != caller:
                    await sio.emit("user_accepted_call", {"from": from_user}, room=user_sid)

@sio.on("webrtc-ice-candidate")
async def webrtc_ice_candidate(sid, data):
    from_user = SID_TO_USER.get(sid)
    to = data.get("to")
    if to:
        to = str(to).strip()
    else:
        to = ""
    
    if not from_user:
        return
    
    room_name = USER_TO_ROOM.get(from_user)
    if not room_name or room_name not in ROOMS:
        return
    
    room = ROOMS[room_name]
    data["from"] = from_user
    
    if to:
        # Send to specific user
        if to in room["users"]:
            await sio.emit("webrtc-ice-candidate", data, room=room["users"][to])
    else:
        # If room call, send to caller
        if room_name in ROOM_CALL_STATE and ROOM_CALL_STATE[room_name]["in_call"]:
            caller = ROOM_CALL_STATE[room_name]["caller"]
            if caller in room["users"] and caller != from_user:
                await sio.emit("webrtc-ice-candidate", data, room=room["users"][caller])
        # Also send to all other participants in room call (if it's a room-wide call)
        if room_name in ROOM_CALL_STATE and ROOM_CALL_STATE[room_name]["in_call"]:
            caller = ROOM_CALL_STATE[room_name]["caller"]
            for username, user_sid in room["users"].items():
                if username != from_user:
                    await sio.emit("webrtc-ice-candidate", data, room=user_sid)

@sio.on("webrtc-hangup")
async def webrtc_hangup(sid):
    from_user = SID_TO_USER.get(sid)
    
    if not from_user:
        return
    
    room_name = USER_TO_ROOM.get(from_user)
    if not room_name or room_name not in ROOMS:
        return
    
    room = ROOMS[room_name]
    
    # Handle hangup based on call type
    if room_name in ROOM_CALL_STATE and ROOM_CALL_STATE[room_name]["in_call"]:
        to = ROOM_CALL_STATE[room_name].get("to", "")
        caller = ROOM_CALL_STATE[room_name].get("caller")
        accepted_by = ROOM_CALL_STATE[room_name].get("accepted_by", [])
        
        # If the caller (initiator) ends the call, end it for everyone
        if from_user == caller:
            ROOM_CALL_STATE[room_name] = {"in_call": False, "caller": None}
            if to == "room":
                # Room call - end for everyone
                await sio.emit("call_ended", {"msg": "Call ended"}, room=room_name)
            else:
                # Specific user call - end for both caller and recipient
                await sio.emit("call_ended", {"msg": "Call ended"}, room=room_name)
                if to in room["users"]:
                    await sio.emit("call_ended", {"msg": "Call ended"}, room=room["users"][to])
        else:
            # Non-caller is hanging up
            # Remove user from accepted list
            if from_user in accepted_by:
                accepted_by.remove(from_user)
                ROOM_CALL_STATE[room_name]["accepted_by"] = accepted_by
            
            if to == "room":
                # Room call logic
                if len(accepted_by) <= 1:
                    # Only caller left (or no one), end the call for everyone
                    ROOM_CALL_STATE[room_name] = {"in_call": False, "caller": None}
                    await sio.emit("call_ended", {"msg": "Call ended"}, room=room_name)
                else:
                    # 2+ users still in call, just notify that this user left
                    await sio.emit("user_left_call", {"from": from_user}, room=room_name)
                    # Notify remaining users that someone left but call continues
                    for username in accepted_by:
                        if username in room["users"]:
                            await sio.emit("call_continues", {"msg": f"{from_user} left the call"}, room=room["users"][username])
            else:
                # 1-to-1 call - always end it when non-caller hangs up
                ROOM_CALL_STATE[room_name] = {"in_call": False, "caller": None}
                if caller and caller in room["users"]:
                    await sio.emit("call_ended", {"msg": "Call ended"}, room=room["users"][caller])
                await sio.emit("call_ended", {"msg": "Call ended"}, room=sid)

@sio.on("call-reject")
async def call_reject(sid):
    from_user = SID_TO_USER.get(sid)
    
    if not from_user:
        return
    
    room_name = USER_TO_ROOM.get(from_user)
    if not room_name or room_name not in ROOMS:
        return
    
    room = ROOMS[room_name]
    
    # If this user rejects, notify the caller
    if room_name in ROOM_CALL_STATE and ROOM_CALL_STATE[room_name]["in_call"]:
        caller = ROOM_CALL_STATE[room_name]["caller"]
        to = ROOM_CALL_STATE[room_name].get("to", "")
        accepted_by = ROOM_CALL_STATE[room_name].get("accepted_by", [])
        
        if to == "room":
            # Room call - check if this user had accepted before rejecting
            if from_user in accepted_by:
                # User was in call, remove them
                accepted_by.remove(from_user)
                ROOM_CALL_STATE[room_name]["accepted_by"] = accepted_by
                
                # If only caller left (or no one), end the call
                if len(accepted_by) <= 1:
                    ROOM_CALL_STATE[room_name] = {"in_call": False, "caller": None}
                    await sio.emit("call_ended", {"msg": "Call ended"}, room=room_name)
                else:
                    # Others still in call
                    await sio.emit("user_left_call", {"from": from_user}, room=room_name)
            else:
                # User just rejected without accepting
                rejected_by = ROOM_CALL_STATE[room_name].get("rejected_by", [])
                if from_user not in rejected_by:
                    rejected_by.append(from_user)
                    ROOM_CALL_STATE[room_name]["rejected_by"] = rejected_by
                
                # Notify caller
                await sio.emit("call_rejected", {"from": from_user}, room=room["users"][caller])
                
                # Check if all recipients rejected (excluding caller)
                total_recipients = len(room["users"]) - 1  # Total users minus caller
                rejected_count = len(rejected_by)
                
                # If all recipients rejected and no one accepted (except caller), end the call
                if rejected_count >= total_recipients and len(accepted_by) <= 1:
                    ROOM_CALL_STATE[room_name] = {"in_call": False, "caller": None}
                    # Notify everyone including the caller
                    await sio.emit("call_ended", {"msg": "Call rejected by all users"}, room=room_name)
                    # Explicitly notify caller to ensure they receive it
                    if caller in room["users"]:
                        await sio.emit("call_ended", {"msg": "Call rejected by all users"}, room=room["users"][caller])
        else:
            # Specific user call - only the intended recipient can reject and end it
            if from_user == to:
                # This is the intended recipient rejecting - end the call immediately
                ROOM_CALL_STATE[room_name] = {"in_call": False, "caller": None}
                await sio.emit("call_rejected", {"from": from_user}, room=room["users"][caller])
                await sio.emit("call_ended", {"msg": f"{from_user} rejected the call"}, room=room["users"][caller])
                await sio.emit("call_ended", {"msg": "Call rejected"}, room=sid)
            else:
                # Other room members can't reject a specific user call
                await sio.emit("error", {"msg": "You are not the recipient of this call"}, room=sid)

@sio.event
async def check_call_state(sid):
    from_user = SID_TO_USER.get(sid)
    
    if not from_user:
        await sio.emit("call_state", {"in_call": False}, room=sid)
        return
    
    room_name = USER_TO_ROOM.get(from_user)
    if not room_name or room_name not in ROOMS:
        await sio.emit("call_state", {"in_call": False}, room=sid)
        return
    
    if room_name in ROOM_CALL_STATE and ROOM_CALL_STATE[room_name]["in_call"]:
        await sio.emit("call_state", {
            "in_call": True,
            "caller": ROOM_CALL_STATE[room_name]["caller"]
        }, room=sid)
    else:
        await sio.emit("call_state", {"in_call": False}, room=sid)

# Export the ASGI app
app = socketio_app

if __name__ == "__main__":
    import uvicorn
    print("\n" + "="*50)
    print("🚀 Chat Server Starting...")
    print("="*50)
    print("📱 Access locally: http://localhost:5000")
    print("🌐 For mobile access, use ngrok:")
    print("   ngrok http 5000")
    print("="*50 + "\n")
    uvicorn.run(app, host="0.0.0.0", port=5000, log_level="info")
