from flask import Flask
import threading
app = Flask(__name__)
@app.route('/')
def home():
    return "Bot online"
threading.Thread(target=lambda: app.run(host="0.0.0.0", port=10000)).start()

import discord
from discord import app_commands
import requests
import os

TOKEN = os.getenv("DISCORD_TOKEN")
SHEET_URL = os.getenv("SHEET_URL")

intents = discord.Intents.default()
client = discord.Client(intents=intents)
tree = app_commands.CommandTree(client)

@client.event
async def on_ready():
    await tree.sync()
    print(f"Listo como {client.user}")

@tree.command(name="redlist", description="Ver ranking REDLIST")
async def redlist(interaction: discord.Interaction):
    await interaction.response.defer()
    data = requests.get(SHEET_URL).json()
    texto = "\n".join([f"{i+1}. {x['jugador']} - {x['puntos']} pts" for i, x in enumerate(data[:10])])
    embed = discord.Embed(title="🏆 REDLIST Ranking", description=texto, color=0xFF0000)
    await interaction.followup.send(embed=embed)

client.run(TOKEN)
