# server.py
from flask import Flask, request, jsonify, send_from_directory
from flask_socketio import SocketIO, emit, join_room, leave_room
import os
from pathlib import Path
from werkzeug.utils import secure_filename

UPLOAD_DIR = Path("uploads")
UPLOAD_DIR.mkdir(exist_ok=True)

app = Flask(__name__)
app.config["SECRET_KEY"] = "replace-with-a-secure-key"
app.config["MAX_CONTENT_LENGTH"] = 50 * 1024 * 1024  # 50MB
socketio = SocketIO(app, cors_allowed_origins="*")

# Room-based system
ROOMS = {}  # room_name -> {"creator": username, "users": {username: sid}}
USER_TO_ROOM = {}  # username -> room_name
SID_TO_USER = {}  # sid -> username
MAX_USERS_PER_ROOM = 5
ROOM_CALL_STATE = {}  # room_name -> {"in_call": True/False, "caller": username, "to": username or "room", "started_at": timestamp, "answered": False, "accepted_by": [list of usernames], "rejected_by": [list of usernames]}
CALL_TIMEOUT = 60  # 1 minute in seconds

@app.route("/")
def index():
    return send_from_directory(".", "client.html")

@app.route("/upload/audio", methods=["POST"])
def upload_audio():
    if "audio" not in request.files:
        return jsonify({"error": "no file"}), 400
    f = request.files["audio"]
    filename = secure_filename(f.filename)
    filename = f"{os.urandom(6).hex()}_{filename}"
    dest = UPLOAD_DIR / filename
    f.save(dest)
    return jsonify({"url": f"/uploads/{filename}"}), 200

@app.route("/uploads/<path:filename>")
def serve_upload(filename):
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
    
    file_ext = Path(filename).suffix.lower()
    mimetype = mime_types.get(file_ext, 'audio/webm')  # Default to webm
    
    return send_from_directory(UPLOAD_DIR, filename, as_attachment=False, mimetype=mimetype)

@socketio.on("connect")
def on_connect():
    print("Client connected", request.sid)
    emit("connected", {"sid": request.sid})

@socketio.on("create_room")
def on_create_room(data):
    room_name = data.get("room_name", "").strip()
    username = data.get("username", "").strip()
    
    if not room_name or not username:
        emit("error", {"msg": "Room name and username required"})
        return
    
    sid = request.sid
    
    # Check if user is already in a room
    if username in USER_TO_ROOM:
        emit("error", {"msg": "You are already in a room. Leave your current room first."})
        return
    
    # Check if room already exists
    if room_name in ROOMS:
        emit("error", {"msg": "Room name already exists. Please choose a different name."})
        return
    
    # Create room
    ROOMS[room_name] = {
        "creator": username,
        "users": {username: sid}
    }
    USER_TO_ROOM[username] = room_name
    SID_TO_USER[sid] = username
    
    # Join socket room
    join_room(room_name)
    
    emit("room_created", {
        "room_name": room_name,
        "username": username,
        "members": [username]
    })
    
    print(f"Room '{room_name}' created by {username}")

@socketio.on("join_room")
def on_join_room(data):
    room_name = data.get("room_name", "").strip()
    username = data.get("username", "").strip()
    
    if not room_name or not username:
        emit("error", {"msg": "Room name and username required"})
        return
    
    sid = request.sid
    
    # Check if user is already in a room
    if username in USER_TO_ROOM:
        emit("error", {"msg": "You are already in a room. Leave your current room first."})
        return
    
    # Check if room exists
    if room_name not in ROOMS:
        emit("error", {"msg": "Room does not exist"})
        return
    
    room = ROOMS[room_name]
    
    # Check if room is full
    if len(room["users"]) >= MAX_USERS_PER_ROOM:
        emit("error", {"msg": f"Room is full (max {MAX_USERS_PER_ROOM} users)"})
        return
    
    # Check if username already exists in room
    if username in room["users"]:
        emit("error", {"msg": "Username already taken in this room. Please choose a different name."})
        return
    
    # Add user to room
    room["users"][username] = sid
    USER_TO_ROOM[username] = room_name
    SID_TO_USER[sid] = username
    
    # Join socket room
    join_room(room_name)
    
    # Notify all users in room about new member
    members = list(room["users"].keys())
    emit("room_joined", {
        "room_name": room_name,
        "username": username,
        "members": members
    }, room=room_name)
    
    print(f"{username} joined room '{room_name}'")

@socketio.on("disconnect")
def on_disconnect():
    sid = request.sid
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
            emit("room_deleted", {"msg": "Room creator left. Room has been deleted."}, room=member_sid)
        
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
                emit("call_ended", {"msg": "Call ended - caller disconnected"}, room=room_name)
        
        # Remove only this user
        del room["users"][username]
        del USER_TO_ROOM[username]
        del SID_TO_USER[sid]
        
        # Notify remaining users
        members = list(room["users"].keys())
        emit("user_left", {
            "username": username,
            "members": members
        }, room=room_name)

@socketio.on("leave_room")
def on_leave_room():
    sid = request.sid
    username = SID_TO_USER.get(sid)
    
    if not username:
        emit("error", {"msg": "You are not in any room"})
        return
    
    room_name = USER_TO_ROOM.get(username)
    if not room_name or room_name not in ROOMS:
        emit("error", {"msg": "Room not found"})
        return
    
    room = ROOMS[room_name]
    is_creator = room["creator"] == username
    
    # Leave socketio room
    leave_room(room_name)
    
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
            emit("room_deleted", {"msg": "Room creator left. Room has been deleted."}, room=member_sid)
        
        del ROOMS[room_name]
        # Clear call state if exists
        if room_name in ROOM_CALL_STATE:
            del ROOM_CALL_STATE[room_name]
        emit("left_room", {"msg": "You left the room and it has been deleted."})
    else:
        # If user leaving was in a call, end the call
        if room_name in ROOM_CALL_STATE and ROOM_CALL_STATE[room_name]["in_call"]:
            if ROOM_CALL_STATE[room_name]["caller"] == username:
                # Caller left, end call for everyone
                ROOM_CALL_STATE[room_name] = {"in_call": False, "caller": None}
                emit("call_ended", {"msg": "Call ended - caller left"}, room=room_name)
        
        # Remove only this user
        del room["users"][username]
        del USER_TO_ROOM[username]
        del SID_TO_USER[sid]
        
        # Notify remaining users
        members = list(room["users"].keys())
        emit("user_left", {
            "username": username,
            "members": members
        }, room=room_name)
        
        emit("left_room", {"msg": "You left the room."})

@socketio.on("get_members")
def on_get_members():
    sid = request.sid
    username = SID_TO_USER.get(sid)
    
    if not username:
        emit("error", {"msg": "You are not in any room"})
        return
    
    room_name = USER_TO_ROOM.get(username)
    if not room_name or room_name not in ROOMS:
        emit("error", {"msg": "Room not found"})
        return
    
    room = ROOMS[room_name]
    emit("members_list", {"members": list(room["users"].keys())})

@socketio.on("msg")
def on_msg(data):
    sid = request.sid
    from_user = SID_TO_USER.get(sid)
    to = data.get("to")
    if to:
        to = str(to).strip()
    else:
        to = ""
    
    if not from_user:
        emit("error", {"msg": "You are not in any room"})
        return
    
    room_name = USER_TO_ROOM.get(from_user)
    if not room_name or room_name not in ROOMS:
        emit("error", {"msg": "Room not found"})
        return
    
    room = ROOMS[room_name]
    
    # Check if there are at least 2 users in the room
    if len(room["users"]) < 2:
        emit("error", {"msg": "At least 2 users must be in the room to send messages"}, room=sid)
        return
    
    data["from"] = from_user
    
    # If 'to' is specified, send to that specific user in the room
    if to:
        # Check if recipient is in the room
        if to not in room["users"]:
            emit("error", {"msg": f"User '{to}' not found in room"})
            return
        # Send to specific user
        emit("msg", data, room=room["users"][to])
        # Also send back to sender so they see their own messages
        emit("msg", data, room=sid)
    else:
        # Broadcast to all users in room
        emit("msg", data, room=room_name)

@socketio.on("webrtc-offer")
def webrtc_offer(data):
    sid = request.sid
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
        emit("error", {"msg": "At least 2 users must be in the room to make a call"}, room=sid)
        return
    
    # Check if room is already in a call
    if room_name in ROOM_CALL_STATE and ROOM_CALL_STATE[room_name]["in_call"]:
        caller = ROOM_CALL_STATE[room_name]["caller"]
        if caller != from_user:
            emit("error", {"msg": f"Room is already in a call with {caller}"}, room=sid)
            return
    
    # Mark room as in call with timestamp
    import time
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
            emit("error", {"msg": f"User '{to}' not found in room"}, room=sid)
            return
        emit("incoming_call", {"caller": from_user, "to": to, "sdp": data.get("sdp")}, room=room["users"][to])
        emit("call_ringing", {"caller": from_user, "to": to}, room=sid)
        # Notify room that a call started
        emit("call_started", {"caller": from_user, "to": to}, room=room_name)
        
        # Set timeout for specific user call
        def timeout_call():
            import time as time_module
            time_module.sleep(CALL_TIMEOUT)
            if room_name in ROOM_CALL_STATE and ROOM_CALL_STATE[room_name]["in_call"]:
                if not ROOM_CALL_STATE[room_name].get("answered", False):
                    ROOM_CALL_STATE[room_name] = {"in_call": False, "caller": None}
                    emit("call_timeout", {"msg": "Call timed out - no answer"}, room=sid)
                    emit("call_ended", {"msg": "Call timed out"}, room=room["users"][to])
        
        from threading import Thread
        Thread(target=timeout_call, daemon=True).start()
    else:
        # Broadcast to all users in room (except caller)
        for username, user_sid in room["users"].items():
            if username != from_user:
                emit("incoming_call", {"caller": from_user, "to": "room", "sdp": data.get("sdp")}, room=user_sid)
        emit("call_ringing", {"caller": from_user, "to": "room"}, room=sid)
        # Notify room that a call started
        emit("call_started", {"caller": from_user, "to": "room"}, room=room_name)
        
        # Set timeout for room call
        def timeout_room_call():
            import time as time_module
            time_module.sleep(CALL_TIMEOUT)
            if room_name in ROOM_CALL_STATE and ROOM_CALL_STATE[room_name]["in_call"]:
                accepted_by = ROOM_CALL_STATE[room_name].get("accepted_by", [])
                # If only caller is in accepted_by (no one else accepted), end the call
                if len(accepted_by) <= 1:
                    ROOM_CALL_STATE[room_name] = {"in_call": False, "caller": None}
                    emit("call_timeout", {"msg": "Call timed out - no one answered"}, room=sid)
                    emit("call_ended", {"msg": "Call timed out"}, room=room_name)
        
        from threading import Thread
        Thread(target=timeout_room_call, daemon=True).start()

@socketio.on("webrtc-answer")
def webrtc_answer(data):
    sid = request.sid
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
            emit("webrtc-answer", data, room=room["users"][to])
            emit("call_accepted", {"from": from_user}, room=room["users"][to])
    else:
        # Room call - send answer to caller and notify others
        if room_name in ROOM_CALL_STATE and ROOM_CALL_STATE[room_name]["in_call"]:
            caller = ROOM_CALL_STATE[room_name]["caller"]
            if caller in room["users"]:
                emit("webrtc-answer", data, room=room["users"][caller])
                emit("call_accepted", {"from": from_user, "is_room_call": True}, room=room["users"][caller])
            # Notify other room members that someone accepted (but they still need to accept)
            for username, user_sid in room["users"].items():
                if username != from_user and username != caller:
                    emit("user_accepted_call", {"from": from_user}, room=user_sid)

@socketio.on("webrtc-ice-candidate")
def webrtc_ice_candidate(data):
    sid = request.sid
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
            emit("webrtc-ice-candidate", data, room=room["users"][to])
    else:
        # If room call, send to caller
        if room_name in ROOM_CALL_STATE and ROOM_CALL_STATE[room_name]["in_call"]:
            caller = ROOM_CALL_STATE[room_name]["caller"]
            if caller in room["users"] and caller != from_user:
                emit("webrtc-ice-candidate", data, room=room["users"][caller])
        # Also send to all other participants in room call (if it's a room-wide call)
        if room_name in ROOM_CALL_STATE and ROOM_CALL_STATE[room_name]["in_call"]:
            caller = ROOM_CALL_STATE[room_name]["caller"]
            for username, user_sid in room["users"].items():
                if username != from_user:
                    emit("webrtc-ice-candidate", data, room=user_sid)

@socketio.on("webrtc-hangup")
def webrtc_hangup():
    sid = request.sid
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
                emit("call_ended", {"msg": "Call ended"}, room=room_name)
            else:
                # Specific user call - end for both caller and recipient
                emit("call_ended", {"msg": "Call ended"}, room=room_name)
                if to in room["users"]:
                    emit("call_ended", {"msg": "Call ended"}, room=room["users"][to])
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
                    emit("call_ended", {"msg": "Call ended"}, room=room_name)
                else:
                    # 2+ users still in call, just notify that this user left
                    emit("user_left_call", {"from": from_user}, room=room_name)
                    # Notify remaining users that someone left but call continues
                    for username in accepted_by:
                        if username in room["users"]:
                            emit("call_continues", {"msg": f"{from_user} left the call"}, room=room["users"][username])
            else:
                # 1-to-1 call - always end it when non-caller hangs up
                ROOM_CALL_STATE[room_name] = {"in_call": False, "caller": None}
                if caller and caller in room["users"]:
                    emit("call_ended", {"msg": "Call ended"}, room=room["users"][caller])
                emit("call_ended", {"msg": "Call ended"}, room=sid)

@socketio.on("call-reject")
def call_reject():
    sid = request.sid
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
                    emit("call_ended", {"msg": "Call ended"}, room=room_name)
                else:
                    # Others still in call
                    emit("user_left_call", {"from": from_user}, room=room_name)
            else:
                # User just rejected without accepting
                rejected_by = ROOM_CALL_STATE[room_name].get("rejected_by", [])
                if from_user not in rejected_by:
                    rejected_by.append(from_user)
                    ROOM_CALL_STATE[room_name]["rejected_by"] = rejected_by
                
                # Notify caller
                emit("call_rejected", {"from": from_user}, room=room["users"][caller])
                
                # Check if all recipients rejected (excluding caller)
                total_recipients = len(room["users"]) - 1  # Total users minus caller
                rejected_count = len(rejected_by)
                
                # If all recipients rejected and no one accepted (except caller), end the call
                if rejected_count >= total_recipients and len(accepted_by) <= 1:
                    ROOM_CALL_STATE[room_name] = {"in_call": False, "caller": None}
                    # Notify everyone including the caller
                    emit("call_ended", {"msg": "Call rejected by all users"}, room=room_name)
                    # Explicitly notify caller to ensure they receive it
                    if caller in room["users"]:
                        emit("call_ended", {"msg": "Call rejected by all users"}, room=room["users"][caller])
        else:
            # Specific user call - only the intended recipient can reject and end it
            if from_user == to:
                # This is the intended recipient rejecting - end the call immediately
                ROOM_CALL_STATE[room_name] = {"in_call": False, "caller": None}
                emit("call_rejected", {"from": from_user}, room=room["users"][caller])
                emit("call_ended", {"msg": f"{from_user} rejected the call"}, room=room["users"][caller])
                emit("call_ended", {"msg": "Call rejected"}, room=sid)
            else:
                # Other room members can't reject a specific user call
                emit("error", {"msg": "You are not the recipient of this call"}, room=sid)

@socketio.on("check_call_state")
def check_call_state():
    sid = request.sid
    from_user = SID_TO_USER.get(sid)
    
    if not from_user:
        emit("call_state", {"in_call": False})
        return
    
    room_name = USER_TO_ROOM.get(from_user)
    if not room_name or room_name not in ROOMS:
        emit("call_state", {"in_call": False})
        return
    
    if room_name in ROOM_CALL_STATE and ROOM_CALL_STATE[room_name]["in_call"]:
        emit("call_state", {
            "in_call": True,
            "caller": ROOM_CALL_STATE[room_name]["caller"]
        })
    else:
        emit("call_state", {"in_call": False})

if __name__ == "__main__":
    print("\n" + "="*50)
    print("🚀 Chat Server Starting...")
    print("="*50)
    print("📱 Access locally: http://localhost:5000")
    print("🌐 For mobile access, use ngrok:")
    print("   ngrok http 5000")
    print("="*50 + "\n")
    socketio.run(app, host="0.0.0.0", port=5000, debug=True)