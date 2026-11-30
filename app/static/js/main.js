
function updateLiveOnlineCount() {
        fetch('/api/online_count')
            .then(res => res.json())
            .then(data => {
                // Update the number inside the button
                const countElement = document.getElementById('liveUserCount');
                if (countElement) {
                    countElement.innerText = data.count;
                }
            })
            .catch(err => console.error("Failed to fetch live users", err));
    }
    
    // Fetch the count immediately when the page loads
    updateLiveOnlineCount();
    
    // Silently update the count in the background every 60 seconds (reduced from 15s to save server load)
    setInterval(updateLiveOnlineCount, 60000);

    /* DISABLED FOR HOSTPINNACLE
                // Start Persistent Alarm (1 Hour Loop)
                stopEmergencyAlert(); // Clear any old ones
                
                const playLoop = () => {
                    sosAudio1.play().catch(e => console.log("Audio blocked"));
                    setTimeout(() => {
                        sosAudio2.play().catch(e => console.log("Audio blocked"));
                    }, 3000);
                };

                playLoop();
                sosAlarmInterval = setInterval(playLoop, 7000);

                // Auto-stop after 1 hour
                sosTimeout = setTimeout(() => {
                    stopEmergencyAlert();
                }, 3600000); 
                
                if (navigator.vibrate) navigator.vibrate([500, 200, 500, 200, 500]);
            });

            globalSocket.on('receive_sos_stop', (data) => {
                // Remote signal to stop the alarm
                stopEmergencyAlert();
                if (data.sender_id !== myUserId) {
                    alert("✅ Emergency Resolved: The student is now safe.");
                }
            });

            window.stopGlobalEmergencySOS = function() {
                if (!confirm("Confirm you are safe? This will silence the alarm for ALL students.")) return;
                globalSocket.emit('stop_emergency_sos', { sender_id: myUserId });
                stopEmergencyAlert();
            };

            window.stopEmergencyAlert = function() {
                document.getElementById('emergencyOverlay').classList.remove('active');
                clearInterval(sosAlarmInterval);
                clearTimeout(sosTimeout);
                sosAudio1.pause(); sosAudio1.currentTime = 0;
                sosAudio2.pause(); sosAudio2.currentTime = 0;
            };

            // === 💡 SOS TOOLTIP LOGIC ===
            window.closeSosTooltip = function() {
                document.getElementById('sosTooltip').style.display = 'none';
                localStorage.setItem('sos_tooltip_closed', 'true');
            };

            // Show tooltip on load if not previously closed
            setTimeout(() => {
                if (!localStorage.getItem('sos_tooltip_closed')) {
                    document.getElementById('sosTooltip').style.display = 'block';
                }
            }, 2000);

            window.triggerEmergencySOS = function() {
                if (!confirm("🚨 CONFIRM EMERGENCY 🚨\n\nAre you in immediate danger? This will alert ALL online users and share your current location.")) return;

                const btn = document.getElementById('sosTriggerBtn');
                btn.disabled = true;
                btn.style.opacity = '0.5';

                // Try to get location
                if (navigator.geolocation) {
                    navigator.geolocation.getCurrentPosition((pos) => {
                        const payload = {
                            sender_id: myUserId,
                            latitude: pos.coords.latitude,
                            longitude: pos.coords.longitude
                        };
                        globalSocket.emit('emergency_sos', payload);
                        alert("🚨 SOS DISPATCHED! Stay safe, help is being notified.");
                        setTimeout(() => { btn.disabled = false; btn.style.opacity = '1'; }, 10000);
                    }, (err) => {
                        // Emit even without location
                        globalSocket.emit('emergency_sos', { sender_id: myUserId });
                        alert("🚨 SOS DISPATCHED! (Location access denied, but users notified)");
                        setTimeout(() => { btn.disabled = false; btn.style.opacity = '1'; }, 10000);
                    });
                } else {
                    globalSocket.emit('emergency_sos', { sender_id: myUserId });
                    alert("🚨 SOS DISPATCHED!");
                    setTimeout(() => { btn.disabled = false; btn.style.opacity = '1'; }, 10000);
                }
            };
            
            globalSocket.on('incoming_call', (data) => {
                // Prevent popup if already on the call page
                if (window.location.pathname.includes('/call/')) return; 

                globalIncomingCallerId = data.caller_id;
                
                // Configure UI elements
                document.getElementById('gIncImg').src = data.caller_img || '/static/img/placeholder.png';
                document.getElementById('gIncName').innerText = data.caller_name || 'A Student';
                
                const isVideo = data.is_video === true || data.is_video === 'true';
                const callColor = isVideo ? '#A855F7' : '#38BDF8';
                
                document.getElementById('gIncType').innerText = isVideo ? '📹 Incoming Video Call' : '🎙 Incoming Voice Call';
                document.getElementById('gIncType').style.color = callColor;
                document.getElementById('gIncImg').style.borderColor = callColor;
                
                // Update ring animation colors
                document.querySelectorAll('.g-ring').forEach(ring => {
                    ring.style.borderColor = callColor;
                });

                // Configure answer button redirection
                document.getElementById('gBtnAnswer').onclick = function() {
                    playGlobalRingtone(false);
                    document.getElementById('globalIncomingCall').classList.remove('active');
                    window.location.href = `/call/${data.caller_id}?action=answer&video=${isVideo}`;
                };

                // Trigger modal and audio
                document.getElementById('globalIncomingCall').classList.add('active');
                playGlobalRingtone(true);
            });

            globalSocket.on('call_ended', () => {
                playGlobalRingtone(false);
                document.getElementById('globalIncomingCall').classList.remove('active');
                globalIncomingCallerId = null;
            });
        }

        function globalDeclineCall() {
            playGlobalRingtone(false);
            document.getElementById('globalIncomingCall').classList.remove('active');
            if (globalIncomingCallerId) {
                globalSocket.emit('end_call', { target_id: globalIncomingCallerId, reason: 'declined' });
                globalIncomingCallerId = null;
            }
        }
    }
    */

document.addEventListener("DOMContentLoaded", () => {
    const bgContainer = document.getElementById('dreamscape-bg');
    if (!bgContainer || typeof gsap === 'undefined') return;

    // Respect accessibility preferences
    if (window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
        return;
    }

    // Keep active orb count lean for 60fps responsiveness (6 on desktop, 3 on mobile)
    const isMobile = window.innerWidth <= 768;
    const orbCount = isMobile ? 3 : 6;
    const maxImgId = 27;
    const activeTimelines = [];

    for (let i = 1; i <= orbCount; i++) {
        const orb = document.createElement('div');
        orb.className = 'love-orb';
        
        const imgIndex = ((i * 4) % maxImgId) + 1;
        orb.style.backgroundImage = `url('/static/img/${imgIndex}.jpg')`;
        
        const size = Math.round(gsap.utils.random(isMobile ? 54 : 64, isMobile ? 80 : 96));
        orb.style.width = `${size}px`;
        orb.style.height = `${size}px`;
        
        bgContainer.appendChild(orb);
        animateOrb(orb, true);
    }

    // Tab visibility handling: pause GSAP timelines when inactive to save 100% CPU
    document.addEventListener('visibilitychange', () => {
        if (document.hidden) {
            activeTimelines.forEach(tl => tl.pause());
        } else {
            activeTimelines.forEach(tl => tl.resume());
        }
    });

    function animateOrb(orb, isInitialWave = false) {
        const winW = window.innerWidth;
        const winH = window.innerHeight;
        const startX = gsap.utils.random(24, winW - 90);
        
        const startY = isInitialWave 
            ? gsap.utils.random(winH * 0.15, winH * 0.9)
            : winH + 100;
            
        const duration = gsap.utils.random(22, 38);
        const delay = isInitialWave ? gsap.utils.random(0, 3) : gsap.utils.random(0, 6);
        const targetOpacity = gsap.utils.random(0.18, 0.32);
        const driftX = gsap.utils.random(-50, 50);

        gsap.set(orb, {
            x: startX,
            y: startY,
            opacity: isInitialWave ? targetOpacity * 0.75 : 0,
            scale: gsap.utils.random(0.85, 1.05),
            force3D: true
        });

        const tl = gsap.timeline({
            delay: delay,
            onComplete: () => {
                const idx = activeTimelines.indexOf(tl);
                if (idx > -1) activeTimelines.splice(idx, 1);
                animateOrb(orb, false);
            }
        });

        activeTimelines.push(tl);

        // Snappy fade in, smooth upward float, and clean fade out
        tl.to(orb, {
            opacity: targetOpacity,
            duration: isInitialWave ? 2 : duration * 0.15,
            ease: "sine.out"
        })
        .to(orb, {
            y: -140,
            x: startX + driftX,
            duration: duration,
            ease: "none"
        }, "<")
        .to(orb, {
            opacity: 0,
            duration: duration * 0.15,
            ease: "sine.in"
        }, `-=${duration * 0.15}`);
    }
});
