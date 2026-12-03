import { WGo } from "./wgo";

import { BasicPlayer } from "./basicplayer";
import { Component } from "./basicplayer.component";
import { parseCgosAnalysis } from "./cgos_analysis";

const prepare_dom = function() {
	this.box = document.createElement("div");
	this.box.className = "wgo-box-wrapper wgo-comments-wrapper";
	this.element.appendChild(this.box);
	
	this.comments_title = document.createElement("div");
	this.comments_title.className = "wgo-box-title";
	this.comments_title.innerHTML = WGo.t("comments");
	this.box.appendChild(this.comments_title);
	
	this.comments = document.createElement("div");
	this.comments.className = "wgo-comments-content";
	this.box.appendChild(this.comments);
	
	this.help = document.createElement("div");
	this.help.className = "wgo-help";
	this.help.style.display = "none";
	this.comments.appendChild(this.help);
	
	this.notification = document.createElement("div");
	this.notification.className = "wgo-notification";
	this.notification.style.display = "none";
	this.comments.appendChild(this.notification);
	
	this.comment_text = document.createElement("div");
	this.comment_text.className = "wgo-comment-text"; 
	this.comments.appendChild(this.comment_text);
}

const mark = function(move) {
	let x,y;
	
	x = move.charCodeAt(0)-'a'.charCodeAt(0);
	if(x < 0) x += 'a'.charCodeAt(0)-'A'.charCodeAt(0);
	if(x > 7) x--;
	y = (move.charCodeAt(1)-'0'.charCodeAt(0));
	if(move.length > 2) y = y*10+(move.charCodeAt(2)-'0'.charCodeAt(0));
	y = this.kifuReader.game.size-y;

	this._tmp_mark = {type:'MA', x:x, y:y};
	this.board.addObject(this._tmp_mark);
}

const unmark = function() {
	this.board.removeObject(this._tmp_mark);
	delete this._tmp_mark;
}

const search_nodes = function(nodes, player) {
	for(const i in nodes) {
		if(nodes[i].className && nodes[i].className == "wgo-move-link") {
			nodes[i].addEventListener("mouseover", mark.bind(player, nodes[i].innerHTML));
			nodes[i].addEventListener("mouseout", unmark.bind(player));
		}
		else if(nodes[i].childNodes && nodes[i].childNodes.length) search_nodes(nodes[i].childNodes, player);
	}
}	

const format_info = function(info, title) {
	const ret = document.createElement("div");
	ret.className = "wgo-info-list";
	if(title) {
		const infoTitle = document.createElement("div");
		infoTitle.className = "wgo-info-title";
		infoTitle.textContent = WGo.t("gameinfo");
		ret.appendChild(infoTitle);
	}
	for(const key in info) {
		const item = document.createElement("div");
		item.className = "wgo-info-item";

		const label = document.createElement("span");
		label.className = "wgo-info-label";
		label.textContent = key;
		item.appendChild(label);

		const value = document.createElement("span");
		value.className = "wgo-info-value";
		if(key == WGo.t("RE")) {
			const show = document.createElement("button");
			show.type = "button";
			show.textContent = WGo.t("show");
			show.title = WGo.t("res-show-tip");
			show.addEventListener("click", function() {
				value.textContent = info[key];
			});
			value.appendChild(show);
		}
		else {
			value.textContent = info[key];
		}
		item.appendChild(value);
		ret.appendChild(item);
	}
	return ret;
}

/**
 * Implements box for comments and game informations.
 */

export const CommentBox = WGo.extendClass(Component, function(player) {
	this.super(player);
	this.player = player;
	
	this.element.className = "wgo-commentbox";
	
	prepare_dom.call(this);
	
	player.addEventListener("kifuLoaded", function(e) {
		/*
		if(e.kifu.hasComments()) {
		*/
			this.comments_title.innerHTML = WGo.t("comments");
			this.element.className = "wgo-commentbox";
			
			this._update = function(e) {
				this.setComments(e);
			}.bind(this);
			
			player.addEventListener("update", this._update);
		/*
		}
		else {
			this.comments_title.innerHTML = WGo.t("gameinfo");
			this.element.className = "wgo-commentbox wgo-gameinfo";
			
			if(this._update) {
				player.removeEventListener("update", this._update);
				delete this._update;
			}
			this.comment_text.innerHTML = format_info(e.target.getGameInfo());
		}
		*/
	}.bind(this));
	
	player.notification = function(text) {
		if(text) {
			this.notification.style.display = "block";
			this.notification.innerHTML = text;
			this.is_notification = true;
		}
		else {
			this.notification.style.display = "none";
			this.is_notification = false;
		}
	}.bind(this);
	
	player.help = function(text) {
		if(text) {
			this.help.style.display = "block";
			this.help.innerHTML = text;
			this.is_help = true;
		}
		else {
			this.help.style.display = "none";
			this.is_help = false;
		}
	}.bind(this);
});

CommentBox.prototype.setComments = function(e) {
	if(this.player._tmp_mark) unmark.call(this.player);

	let msg = null;
	if(!e.node.parent) {
		msg = format_info(e.target.getGameInfo(), true);
	}
	
	this.comment_text.replaceChildren();
	if(msg) this.comment_text.appendChild(msg);

	const commentText = this.getCommentText(e.node.comment, this.player.config.formatNicks, this.player.config.formatMoves, e.node.CC);
	if(commentText) {
		const commentElement = document.createElement("div");
		commentElement.innerHTML = commentText;
		while(commentElement.firstChild) this.comment_text.appendChild(commentElement.firstChild);
	}

	if(this.player.config.formatMoves) {
		if(this.comment_text.childNodes && this.comment_text.childNodes.length) search_nodes(this.comment_text.childNodes, this.player);
	}
};

CommentBox.prototype.getCommentText = function(comment, formatNicks, formatMoves, cgos) {
	// to avoid XSS we must transform < and > to entities, it is highly recomanded not to change it
	//.replace(/</g,"&lt;").replace(/>/g,"&gt;") : "";
	let comm = "";
	if(comment) {
		comm =  "<p>"+WGo.filterHTML(comment).replace(/\n/g, "</p><p>")+"</p>";
		if(formatNicks) comm = comm.replace(/(<p>)([^:]{3,}:)\s/g, '<p><span class="wgo-comments-nick">$2</span> ');
		if(formatMoves) comm = comm.replace(/\b[a-zA-Z]1?\d\b/g, '<a href="javascript:void(0)" class="wgo-move-link">$&</a>');
	}
	if (cgos) {
		const analyze = parseCgosAnalysis(cgos);
		if (analyze) {
			try {
				let analysisComment = "";
				analysisComment += "<h1>CGOS analyze</h1>";
				if (analyze.visits != null || analyze.winrate != null || analyze.score != null) {
					analysisComment += "<h2>root</h2>";
				}
				if (analyze.visits != null) {
					analysisComment += "visits:"+(+analyze.visits)+"<br>";
				}
				if (analyze.winrate != null) {
					analysisComment += "win:"+((+analyze.winrate)*100).toFixed(1)+"%<br>";
				}
				if (analyze.score != null) {
					analysisComment += "score:"+(+analyze.score).toFixed(1)+"<br>";
				}
				if (analyze.moves && analyze.moves.length > 0) {
					analysisComment += "<h2>pv</h2>";
					const info = analyze.moves[0];
					if (info.move != null) {
						analysisComment += "move:"+'<a href="javascript:void(0)" class="wgo-move-link">'+WGo.filterHTML(info.move)+"</a><br>";
					}
					if (info.visits != null) {
						analysisComment += "visits:"+(+info.visits)+"<br>";
					}
					if (info.winrate != null) {
						analysisComment += "win:"+((+info.winrate)*100).toFixed(1)+"%<br>";
					}
					if (info.score != null) {
						analysisComment += "score:"+(+info.score).toFixed(1)+"<br>";
					}
					if (info.prior != null) {
						analysisComment += "prior:"+((+info.prior)*100).toFixed(1)+"%<br>";
					}
					if (info.pv != null) {
						const moves = info.pv.split(" ");
						if (info.move && moves[0] != info.move) {
							moves.unshift(info.move)
						}
						analysisComment += "pv:";
						for (let k = 0; k < moves.length; k++) {
							analysisComment += " "+(k+1)+":"+'<a href="javascript:void(0)" class="wgo-move-link">'+WGo.filterHTML(moves[k])+"</a>";
						}
						analysisComment += "<br>";
					}
				}
				comm += analysisComment;
			} catch(error) {
				console.warn("Unable to render CGOS analysis", error);
			}
		}
	}
	return comm;
};

/**
 * Adding 2 configuration to BasicPlayer:
 *
 * - formatNicks: tries to highlight nicknames in comments (default: true)
 * - formatMoves: tries to highlight coordinates in comments (default: true)
 */
 
BasicPlayer.default.formatNicks = true;
BasicPlayer.default.formatMoves = true;

BasicPlayer.attributes["data-wgo-formatnicks"] = function(value) {
	if(value.toLowerCase() == "false") this.formatNicks = false;
}
	
BasicPlayer.attributes["data-wgo-formatmoves"] = function(value) {
	if(value.toLowerCase() == "false") this.formatMoves = false;
}

BasicPlayer.layouts["right_top"].right.push("CommentBox");
BasicPlayer.layouts["right"].right.push("CommentBox");
BasicPlayer.layouts["one_column"].bottom.push("CommentBox");

WGo.i18n.en["comments"] = "Comments";
WGo.i18n.en["gameinfo"] = "Game info";

BasicPlayer.component.CommentBox = CommentBox
