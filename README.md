# SOP Research Engine

Trabajando desde Claude Code

## Panel operativo local

Abre [Decisión patrimonial](http://127.0.0.1:8765/#patrimonio) en el Mac que
tiene los Excel. Cada recarga consulta los libros guardados de AMS y AML por
separado y solo sincroniza los datos del día verificados. Si no puede comprobar
un libro, identifica el saldo de ese patrimonio como anterior y no presenta una
evaluación vigente. Guarda los cambios en el Excel de cartera antes de recargar.

El panel no ejecuta operaciones ni modifica los libros de origen, los cierres
mensuales o Proyecciones. Los datos públicos de mercado se reutilizan hasta 15
minutos; los Excel se comprueban en cada recarga. El HTML de `outputs/` sigue
siendo una copia estática, no la URL que se actualiza al recargar.

El servicio escucha solo en este Mac. En una instalación sin arranque automático,
se puede iniciar desde la raíz con `python3 serve_dashboard.py`.

[Tesis del S&P 500](http://127.0.0.1:8765/#tesis) reúne previsiones de beneficios,
liderazgo y concentración bursátil, y valoración. Solo los dos indicadores
de MSCI tienen semáforo: se aplican los umbrales de la especificación de dominancia.
La hora de consulta no sustituye a la fecha de la ficha. Si falla la fuente se
mantiene la última lectura validada con su aviso; no se generan aún notificaciones
ni se guarda un histórico propio de alertas.
