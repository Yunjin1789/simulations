import pygame
import sys
import math
import pygame.gfxdraw

# DC Motor parameters
torque = 0.1      # Nm (constant torque when ON)
friction = 0.01   # Nm/(rad/s)
J = 0.01          # kg*m^2 (moment of inertia)
dt = 0.02         # simulation timestep (s)

# Initial state
omega = 0.0       # angular velocity (rad/s)
theta = 0.0       # angle (rad)
motor_on = False

# Pygame setup
WIDTH, HEIGHT = 600, 400
WHITE = (255,255,255)
BLACK = (0,0,0)
RED = (255,0,0)
GREEN = (0,255,0)
BLUE = (0,0,255)

pygame.init()
screen = pygame.display.set_mode((WIDTH, HEIGHT))
pygame.display.set_caption('DC Motor ON/OFF Simulation')
font = pygame.font.SysFont(None, 32)
clock = pygame.time.Clock()

# Button setup
button_rect = pygame.Rect(450, 50, 120, 50)

# Motor parameter names and initial values
param_names = [
    'Rated Voltage', 'Rated Current', 'Rated Speed', 'Rated Torque', 'Max Torque',
    'Rotor Inertia', 'Friction', 'Armature Resistance', 'Armature Inductance',
    'Mechanical Time Constant', 'Electrical Time Constant', 'Max Allowable Current',
    'Max Speed', 'Efficiency', 'Load'
]
param_defaults = {
    'Rated Voltage': 12.0,
    'Rated Current': 1.0,
    'Rated Speed': 3000.0,
    'Rated Torque': 0.1,
    'Max Torque': 0.2,
    'Rotor Inertia': 0.01,
    'Friction': 0.01,
    'Armature Resistance': 1.0,
    'Armature Inductance': 0.01,
    'Mechanical Time Constant': 0.1,
    'Electrical Time Constant': 0.01,
    'Max Allowable Current': 2.0,
    'Max Speed': 5000.0,
    'Efficiency': 0.85,
    'Load': 0.0
}
param_ranges = {
    'Rated Voltage': (1.0, 48.0),
    'Rated Current': (0.1, 10.0),
    'Rated Speed': (100.0, 10000.0),
    'Rated Torque': (0.01, 1.0),
    'Max Torque': (0.01, 2.0),
    'Rotor Inertia': (0.001, 0.1),
    'Friction': (0.001, 0.1),
    'Armature Resistance': (0.1, 10.0),
    'Armature Inductance': (0.001, 0.1),
    'Mechanical Time Constant': (0.01, 1.0),
    'Electrical Time Constant': (0.001, 0.1),
    'Max Allowable Current': (0.1, 20.0),
    'Max Speed': (100.0, 20000.0),
    'Efficiency': (0.1, 1.0),
    'Load': (0.0, 1.0)
}
param_values = param_defaults.copy()
slider_rects = {}
for i, name in enumerate(param_names):
    slider_rects[name] = pygame.Rect(400, 40 + i*28, 150, 20)
selected_slider = None

# 기어비(Gear Ratio) 파라미터 추가
param_names.append('Gear Ratio')
param_defaults['Gear Ratio'] = 1.0
param_ranges['Gear Ratio'] = (0.1, 10.0)
param_values['Gear Ratio'] = 1.0
slider_rects['Gear Ratio'] = pygame.Rect(400, 40 + len(param_names)*28, 150, 20)

def draw_motor_realistic(theta, omega, motor_on):
    cx, cy = 200, 200
    r_body = 60
    r_shaft = 16
    # Motor body (cylinder)
    pygame.gfxdraw.filled_circle(screen, cx, cy, r_body, (120,120,120))
    pygame.gfxdraw.aacircle(screen, cx, cy, r_body, BLACK)
    # Motor terminals
    pygame.draw.rect(screen, (200,180,0), (cx-40, cy-r_body-12, 20, 12))
    pygame.draw.rect(screen, (200,180,0), (cx+20, cy-r_body-12, 20, 12))
    # Shaft
    shaft_x = cx + int((r_body+r_shaft) * math.cos(theta))
    shaft_y = cy + int((r_body+r_shaft) * math.sin(theta))
    pygame.draw.line(screen, (180,180,180), (cx, cy), (shaft_x, shaft_y), r_shaft)
    pygame.gfxdraw.filled_circle(screen, shaft_x, shaft_y, r_shaft//2, (180,180,180))
    # Info
    txt1 = font.render(f'Angle: {theta:.2f} rad', True, BLACK)
    txt2 = font.render(f'Speed: {omega:.2f} rad/s', True, BLACK)
    txt3 = font.render(f'Motor: {"ON" if motor_on else "OFF"}', True, GREEN if motor_on else RED)
    screen.blit(txt1, (50, 320))
    screen.blit(txt2, (50, 350))
    screen.blit(txt3, (450, 120))

def draw_gear(theta_out, gear_ratio):
    cx, cy = 400, 200
    r_gear = 60
    num_teeth = int(12 * gear_ratio)
    tooth_len = 16
    # Gear body
    pygame.gfxdraw.filled_circle(screen, cx, cy, r_gear, (180,180,220))
    pygame.gfxdraw.aacircle(screen, cx, cy, r_gear, BLACK)
    # Teeth
    for i in range(num_teeth):
        angle = theta_out + 2*math.pi*i/num_teeth
        x1 = cx + int((r_gear) * math.cos(angle))
        y1 = cy + int((r_gear) * math.sin(angle))
        x2 = cx + int((r_gear+tooth_len) * math.cos(angle))
        y2 = cy + int((r_gear+tooth_len) * math.sin(angle))
        pygame.draw.line(screen, (100,100,160), (x1, y1), (x2, y2), 4)
    # Output shaft
    shaft_x = cx + int((r_gear-20) * math.cos(theta_out))
    shaft_y = cy + int((r_gear-20) * math.sin(theta_out))
    pygame.draw.line(screen, (120,120,120), (cx, cy), (shaft_x, shaft_y), 10)

def draw_output_shaft_info(theta_out, omega_out, torque_out):
    txt1 = font.render(f'Out Angle: {theta_out:.2f} rad', True, BLACK)
    txt2 = font.render(f'Out Speed: {omega_out:.2f} rad/s', True, BLACK)
    txt3 = font.render(f'Out Torque: {torque_out:.2f} Nm', True, BLACK)
    screen.blit(txt1, (320, 320))
    screen.blit(txt2, (320, 350))
    screen.blit(txt3, (320, 380))

def draw_button(motor_on):
    pygame.draw.rect(screen, GREEN if not motor_on else RED, button_rect)
    txt = font.render('ON' if not motor_on else 'OFF', True, WHITE)
    screen.blit(txt, (button_rect.x+30, button_rect.y+10))

def draw_slider(name, value, rect, minval, maxval):
    pygame.draw.rect(screen, BLACK, rect, 2)
    # Slider bar
    pos = int((value-minval)/(maxval-minval)*rect.width)
    pygame.draw.rect(screen, GREEN, (rect.x, rect.y, pos, rect.height))
    # Handle
    handle_x = rect.x + pos
    pygame.draw.circle(screen, RED, (handle_x, rect.y+rect.height//2), 8)
    # Label
    txt = font.render(f'{name}: {value:.3f}', True, BLACK)
    screen.blit(txt, (rect.x, rect.y-22))

show_param_window = False
param_window_rect = pygame.Rect(100, 50, 480, 520)

while True:
    for event in pygame.event.get():
        if event.type == pygame.QUIT:
            pygame.quit()
            sys.exit()
        elif event.type == pygame.KEYDOWN:
            if event.key == pygame.K_p:
                show_param_window = not show_param_window
        elif event.type == pygame.MOUSEBUTTONDOWN:
            if show_param_window:
                for name, rect in slider_rects.items():
                    # 슬라이더 위치를 param_window 기준으로 이동
                    slider_rect = rect.move(param_window_rect.x, param_window_rect.y)
                    if slider_rect.collidepoint(event.pos):
                        selected_slider = name
            else:
                if button_rect.collidepoint(event.pos):
                    motor_on = not motor_on
        elif event.type == pygame.MOUSEBUTTONUP:
            selected_slider = None
        elif event.type == pygame.MOUSEMOTION and selected_slider and show_param_window:
            rect = slider_rects[selected_slider].move(param_window_rect.x, param_window_rect.y)
            minval, maxval = param_ranges[selected_slider]
            rel_x = max(rect.x, min(rect.x+rect.width, event.pos[0]))
            value = minval + (rel_x-rect.x)/rect.width*(maxval-minval)
            param_values[selected_slider] = value

    # Motor physics (예시: Rated Torque, Friction, Rotor Inertia, Load만 사용)
    torque = param_values['Rated Torque']
    friction = param_values['Friction']
    J = param_values['Rotor Inertia']
    load = param_values['Load']
    gear_ratio = param_values['Gear Ratio']
    efficiency = param_values['Efficiency']
    T = torque if motor_on else 0.0
    domega = (T - friction * omega - load) / J
    omega += domega * dt
    theta += omega * dt

    # Gear output shaft 계산
    omega_out = omega / gear_ratio if gear_ratio > 0 else 0.0
    torque_out = T * gear_ratio * efficiency
    theta_out = theta / gear_ratio if gear_ratio > 0 else 0.0

    # Drawing
    screen.fill(WHITE)
    draw_motor_realistic(theta, omega, motor_on)
    draw_gear(theta_out, gear_ratio)
    draw_output_shaft_info(theta_out, omega_out, torque_out)
    draw_button(motor_on)
    if show_param_window:
        pygame.draw.rect(screen, (240,240,255), param_window_rect)
        pygame.draw.rect(screen, BLACK, param_window_rect, 2)
        txt = font.render('Motor Parameter Settings (P:닫기)', True, BLACK)
        screen.blit(txt, (param_window_rect.x+20, param_window_rect.y+10))
        for i, name in enumerate(param_names):
            slider_rect = slider_rects[name].move(param_window_rect.x, param_window_rect.y+40)
            draw_slider(name, param_values[name], slider_rect, *param_ranges[name])
    pygame.display.flip()
    clock.tick(int(1/dt))
