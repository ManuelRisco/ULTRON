# Ultron dynamic skill: bromas_personajes (v1)
# Description: Muestra bromas y personajes recurrentes del servidor.
# Triggers: broma, personaje

def run(ctx):
    if 'broma' in ctx['message'].lower():
        return db.query('ultron_ext_personajes_bromas', limit=10)
    elif 'personaje' in ctx['message'].lower():
        return db.query('ultron_ext_personajes_bromas', limit=10)
    else:
        return 'No se reconoce el comando.'
